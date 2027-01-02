/**
 * The scoring weights as a small XML file, to keep, edit or share between workspaces:
 *   <hirecert-config version="1"><scoring><role-match .../><credibility .../></scoring></hirecert-config>
 * Read in the browser only; the server checks the numbers again when they are saved.
 */
const SETS = {
  role_match: { tag: 'role-match', keys: ['github', 'experience', 'projects', 'skills'] },
  credibility: { tag: 'credibility', keys: ['github', 'linkedin', 'web'] },
};
const MAX_CHARS = 100_000;

export const toXml = (weights) => [
  '<?xml version="1.0" encoding="UTF-8"?>',
  '<!-- HireCert scoring. Whole percentages; each line must add up to 100. -->',
  '<hirecert-config version="1">',
  '  <scoring>',
  ...Object.entries(SETS).map(([set, { tag, keys }]) => `    <${tag} ${keys.map((k) => `${k}="${weights[set][k]}"`).join(' ')}/>`),
  '  </scoring>',
  '</hirecert-config>',
  '',
].join('\n');

/** { weights, ignored }: the sets in the file over `current`, and sections this page doesn't read. Throws Error with a message to show. */
export const fromXml = (text, current) => {
  if (text.length > MAX_CHARS) throw new Error('This file is too large to be a scoring file.');
  if (/<!(DOCTYPE|ENTITY)/.test(text)) throw new Error('Remove the DOCTYPE from the file and try again.');
  const doc = new DOMParser().parseFromString(text, 'application/xml');
  if (doc.querySelector('parsererror')) throw new Error('This is not valid XML. Check that every tag and quote is closed.');
  const root = doc.documentElement;
  if (root.localName !== 'hirecert-config') throw new Error('This is not a HireCert file: it should start with <hirecert-config>.');
  if (root.getAttribute('version') !== '1') throw new Error('This file was made for another version of HireCert.');
  const sections = [...root.children];
  const scoring = sections.filter((s) => s.localName === 'scoring');
  if (scoring.length !== 1 || !scoring[0].children.length) throw new Error('The file needs one <scoring> section with the percentages.');

  const weights = { ...current };
  const seen = new Set();
  for (const el of scoring[0].children) {
    const [set, { keys } = {}] = Object.entries(SETS).find(([, s]) => s.tag === el.localName) || [];
    if (!set) throw new Error(`<${el.localName}> isn't something scoring uses.`);
    if (seen.has(set)) throw new Error(`<${el.localName}> is in the file twice.`);
    seen.add(set);
    const unknown = [...el.attributes].find((a) => !keys.includes(a.name));
    if (unknown) throw new Error(`<${el.localName}> has "${unknown.name}", which isn't something it uses.`);
    weights[set] = Object.fromEntries(keys.map((k) => {
      const value = el.getAttribute(k);
      if (value == null) throw new Error(`<${el.localName}> is missing "${k}".`);
      if (!/^\s*\d{1,3}\s*$/.test(value) || Number(value) > 100) throw new Error(`"${k}" in <${el.localName}> must be a whole number from 0 to 100.`);
      return [k, Number(value)];
    }));
    const total = Object.values(weights[set]).reduce((a, b) => a + b, 0);
    if (total !== 100) throw new Error(`<${el.localName}> adds up to ${total}, not 100.`);
  }
  return { weights, ignored: sections.filter((s) => s.localName !== 'scoring').map((s) => s.localName) };
};
