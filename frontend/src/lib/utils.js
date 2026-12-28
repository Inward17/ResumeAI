import { clsx } from "clsx"
import { twMerge } from "tailwind-merge"

export function cn(...inputs) {
  return twMerge(clsx(inputs))
}

/** mailto link for an address from a resume: encoded, so it can't add recipients, a subject or a body */
export const mailto = (email) => `mailto:${encodeURIComponent(email).replace(/%40/g, '@')}`;
