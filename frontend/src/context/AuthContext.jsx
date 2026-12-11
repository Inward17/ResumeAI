import React, { createContext, useState, useEffect, useRef } from 'react';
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
    updateProfile,
    deleteUser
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

const devUser = () => {
    try {
        const uid = sessionStorage.getItem('resumeai.e2e_uid');
        if (uid) return { ...DEV_USER, uid };
    } catch {}
    return DEV_USER;
};

const broadcastLogout = (uid) => {
    if (!uid) return;
    const payload = { type: 'logout', uid, at: Date.now() };
    try {
        if (typeof BroadcastChannel !== 'undefined') {
            const ch = new BroadcastChannel(AUTH_CHANNEL);
            ch.postMessage(payload);
            ch.close();
        }
    } catch {}
    try {
        localStorage.setItem(LOGOUT_STORAGE_KEY, JSON.stringify(payload));
    } catch {}
};

export const AuthProvider = ({ children }) => {
    const [user, setUser] = useState(AUTH_BYPASS ? devUser : null);
    const [loading, setLoading] = useState(!AUTH_BYPASS);
    const [, setProfileVersion] = useState(0);
    const userRef = useRef(user);
    userRef.current = user;

    // Listen for auth state changes and cross-tab sign-outs
    useEffect(() => {
        let unsubscribe = () => {};
        if (AUTH_BYPASS) {
            apiFetch('/api/auth/me').catch(() => {});
        } else {
            unsubscribe = onAuthStateChanged(auth, (nextUser) => {
                setUser(nextUser);
                setLoading(false);
                // Register/refresh the user record on the backend, or clear cached workspace role on sign-out
                if (nextUser) apiFetch('/api/auth/me').catch(() => {});
                else forgetOrg();
            });
        }

        const handleRemoteLogout = (payload) => {
            const activeUid = userRef.current?.uid || (!AUTH_BYPASS ? auth.currentUser?.uid : null);
            if (!payload?.uid || !activeUid || payload.uid !== activeUid) return;
            forgetOrg();
            setUser(null);
            if (!AUTH_BYPASS) signOut(auth).catch(() => {});
        };

        let channel = null;
        try {
            if (typeof BroadcastChannel !== 'undefined') {
                channel = new BroadcastChannel(AUTH_CHANNEL);
                channel.onmessage = (event) => {
                    if (event.data?.type === 'logout') handleRemoteLogout(event.data);
                };
            }
        } catch {}

        const onStorage = (event) => {
            if (event.key !== LOGOUT_STORAGE_KEY || !event.newValue) return;
            try {
                handleRemoteLogout(JSON.parse(event.newValue));
            } catch {}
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
            const uid = userRef.current?.uid || (!AUTH_BYPASS ? auth.currentUser?.uid : null);
            if (!AUTH_BYPASS) await signOut(auth);
            // Next sign-in may be someone else: drop the cached workspace role (lib/permissions.js) and notify matching tabs
            forgetOrg();
            setUser(null);
            broadcastLogout(uid);
            return { success: true };
        } catch (error) {
            return { success: false, error: error.message };
        }
    };

    // Delete the Firebase sign-in after the backend deleted the account's data (Profile page).
    // Firebase signs the user out on success; otherwise sign out here so the deleted account isn't used.
    const deleteSignIn = async () => {
        try {
            if (auth?.currentUser) await deleteUser(auth.currentUser);
            return { success: true };
        } catch (error) {
            await signOut(auth).catch(() => {});
            return { success: false, code: error.code };
        } finally {
            forgetOrg();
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
        deleteSignIn,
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
