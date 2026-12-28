/**
 * Unsent interview notes kept in this browser tab, so a refresh or a click on a menu link doesn't lose them.
 * sessionStorage: gone when the tab closes, because it holds notes about a person.
 */
const name = (key) => `resumeai.draft.${key}`;

export const readDraft = (key) => {
  try { return JSON.parse(sessionStorage.getItem(name(key))); } catch { return null; }
};
export const writeDraft = (key, value) => {
  try { sessionStorage.setItem(name(key), JSON.stringify(value)); } catch { /* storage full or blocked */ }
};
export const clearDraft = (key) => {
  try { sessionStorage.removeItem(name(key)); } catch { /* storage blocked */ }
};
/** Forget the stored draft once `saved` reached the server; anything newer stays. */
export const clearSaved = (key, saved) => {
  if (JSON.stringify(readDraft(key)) === JSON.stringify(saved)) clearDraft(key);
};
