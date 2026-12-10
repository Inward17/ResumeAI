import React, { createContext, useState, useEffect } from 'react';
import {
    signInWithEmailAndPassword,
    createUserWithEmailAndPassword,
    signInWithPopup,
    signOut,
    onAuthStateChanged,
    browserLocalPersistence,
    browserSessionPersistence,
    setPersistence,
    sendPasswordResetEmail,
    sendEmailVerification,
    updateProfile
} from 'firebase/auth';
import { auth, googleProvider } from '../firebase';
import { forgetOrg } from '../lib/permissions';
import { apiFetch } from '../services/api';

export const AuthContext = createContext(null);

// Local testing only: skip sign-in and act as the backend's AUTH_DISABLED user.
// import.meta.env.DEV is false in production builds, so this never ships.
const AUTH_BYPASS = import.meta.env.DEV && import.meta.env.VITE_AUTH_DISABLED === 'true';
const DEV_USER = { uid: 'dev-user', email: 'dev@localhost', emailVerified: true, displayName: 'Local Developer', photoURL: null };

const AUTH_CHANNEL = 'resumeai.auth';
const LOGOUT_STORAGE_KEY = 'resumeai.logout';

const broadcastLogout = () => {
    try {
        if (typeof BroadcastChannel !== 'undefined') {
            const ch = new BroadcastChannel(AUTH_CHANNEL);
            ch.postMessage('logout');
            ch.close();
        }
    } catch {}
    try {
        localStorage.setItem(LOGOUT_STORAGE_KEY, String(Date.now()));
    } catch {}
};

export const AuthProvider = ({ children }) => {
    const [user, setUser] = useState(AUTH_BYPASS ? DEV_USER : null);
    const [loading, setLoading] = useState(!AUTH_BYPASS);
    const [, setProfileVersion] = useState(0);

    // Listen for auth state changes and cross-tab sign-outs
    useEffect(() => {
        if (AUTH_BYPASS) {
            apiFetch('/api/auth/me').catch(() => {});
            return undefined;
        }
        const unsubscribe = onAuthStateChanged(auth, (nextUser) => {
            setUser(nextUser);
            setLoading(false);
            // Register/refresh the user record on the backend, or clear cached workspace role on sign-out
            if (nextUser) apiFetch('/api/auth/me').catch(() => {});
            else forgetOrg();
        });

        const handleRemoteLogout = () => {
            forgetOrg();
            setUser(null);
            signOut(auth).catch(() => {});
        };

        let channel = null;
        try {
            if (typeof BroadcastChannel !== 'undefined') {
                channel = new BroadcastChannel(AUTH_CHANNEL);
                channel.onmessage = (event) => {
                    if (event.data === 'logout') handleRemoteLogout();
                };
            }
        } catch {}

        const onStorage = (event) => {
            if (event.key === LOGOUT_STORAGE_KEY && event.newValue) handleRemoteLogout();
        };
        window.addEventListener('storage', onStorage);

        return () => {
            unsubscribe();
            window.removeEventListener('storage', onStorage);
            if (channel) channel.close();
        };
    }, []);

    // Login with email and password
    const login = async (email, password, rememberMe = false) => {
        try {
            // Set persistence based on remember me
            await setPersistence(auth, rememberMe ? browserLocalPersistence : browserSessionPersistence);
            const result = await signInWithEmailAndPassword(auth, email, password);
            return { success: true, user: result.user };
        } catch (error) {
            return { success: false, error: getErrorMessage(error.code) };
        }
    };

    // Register with email and password
    const register = async (email, password) => {
        try {
            const result = await createUserWithEmailAndPassword(auth, email, password);
            // Invitations only accept verified addresses; a failed send shouldn't block sign-up
            sendEmailVerification(result.user).catch(() => {});
            return { success: true, user: result.user };
        } catch (error) {
            return { success: false, error: getErrorMessage(error.code) };
        }
    };

    // Login with Google
    const loginWithGoogle = async () => {
        try {
            // Always use local persistence for Google sign-in
            await setPersistence(auth, browserLocalPersistence);
            const result = await signInWithPopup(auth, googleProvider);
            return { success: true, user: result.user };
        } catch (error) {
            return { success: false, error: getErrorMessage(error.code) };
        }
    };

    // Logout
    const logout = async () => {
        try {
            await signOut(auth);
            // Next sign-in may be someone else: drop the cached workspace role (lib/permissions.js) and notify other tabs
            forgetOrg();
            broadcastLogout();
            return { success: true };
        } catch (error) {
            return { success: false, error: error.message };
        }
    };

    // Send a password-reset email (email/password accounts)
    const resetPassword = async (email) => {
        try {
            await sendPasswordResetEmail(auth, email);
            return { success: true };
        } catch (error) {
            return { success: false, error: getErrorMessage(error.code) };
        }
    };

    // Update the signed-in user's display name in Firebase
    const updateDisplayName = async (displayName) => {
        try {
            await updateProfile(auth.currentUser, { displayName });
            // Same user object, so bump a counter to re-render consumers
            setProfileVersion(v => v + 1);
            return { success: true };
        } catch (error) {
            return { success: false, error: getErrorMessage(error.code) };
        }
    };

    // Email/password accounts must verify their address before AI screening (backend returns 403)
    const resendVerification = async () => {
        try {
            await sendEmailVerification(auth.currentUser);
            return { success: true };
        } catch (error) {
            return { success: false, error: getErrorMessage(error.code) };
        }
    };

    // After clicking the link: reload the profile and force a new ID token so the backend sees email_verified
    const refreshVerification = async () => {
        try {
            await auth.currentUser.reload();
            if (auth.currentUser.emailVerified) await auth.currentUser.getIdToken(true);
            setProfileVersion(v => v + 1);
            return { success: true, verified: auth.currentUser.emailVerified };
        } catch (error) {
            return { success: false, error: getErrorMessage(error.code) };
        }
    };

    // Helper function to get user-friendly error messages
    const getErrorMessage = (errorCode) => {
        switch (errorCode) {
            case 'auth/email-already-in-use':
                return 'This email is already registered. Please login instead.';
            case 'auth/invalid-email':
                return 'Please enter a valid email address.';
            case 'auth/operation-not-allowed':
                return 'This sign-in method is not enabled.';
            case 'auth/weak-password':
                return 'Password should be at least 6 characters.';
            case 'auth/user-disabled':
                return 'This account has been disabled.';
            case 'auth/user-not-found':
                return 'No account found with this email.';
            case 'auth/wrong-password':
                return 'Incorrect password. Please try again.';
            case 'auth/invalid-credential':
                return 'Invalid email or password. Please try again.';
            case 'auth/too-many-requests':
                return 'Too many failed attempts. Please try again later.';
            case 'auth/missing-email':
                return 'Enter your email address first.';
            case 'auth/popup-closed-by-user':
                return 'Sign-in popup was closed. Please try again.';
            default:
                return 'An error occurred. Please try again.';
        }
    };

    const value = {
        user,
        loading,
        login,
        register,
        loginWithGoogle,
        logout,
        resetPassword,
        updateDisplayName,
        resendVerification,
        refreshVerification
    };

    return (
        <AuthContext.Provider value={value}>
            {children}
        </AuthContext.Provider>
    );
};
