function normalizeMatchText(value) {
  return String(value || "")
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[\\/_.-]+/g, " ")
    .replace(/[^\p{L}\p{N}]+/gu, " ")
    .trim()
    .replace(/\s+/g, " ");
}

function termsFor(asset) {
  const filename = String(asset?.file || "").split(/[\\/]/).pop() || "";
  const stem = filename.replace(/\.[^.]+$/, "");
  const aliases = Array.isArray(asset?.matchAliases)
    ? asset.matchAliases
    : String(asset?.matchAliases || "").split(/[,，;；\n]+/);
  return [...new Set([asset?.name, stem, ...aliases]
    .map(value => String(value || "").trim())
    .filter(Boolean))];
}

function scoreOne(prompt, asset) {
  const normalizedPrompt = normalizeMatchText(prompt);
  if (!normalizedPrompt) return null;
  const promptWords = new Set(normalizedPrompt.split(" "));
  let best = null;
  for (const rawTerm of termsFor(asset)) {
    const term = normalizeMatchText(rawTerm);
    if (term.length < 2) continue;
    const hasCjk = /[\u3400-\u9fff]/.test(term);
    const words = term.split(" ").filter(Boolean);
    const matched = hasCjk
      ? normalizedPrompt.includes(term)
      : words.length > 0 && words.every(word => promptWords.has(word));
    if (!matched) continue;
    const score = term.length + words.length * 4;
    if (!best || score > best.score) best = { score, term: rawTerm };
  }
  return best;
}

export function buildAssetMatches(prompt, images, audios) {
  const imageMatches = (images || [])
    .map(asset => ({ kind: "images", asset, match: scoreOne(prompt, asset) }))
    .filter(item => item.match)
    .sort((a, b) => b.match.score - a.match.score);
  const audioMatches = (audios || [])
    .filter(asset => (asset.audioGroup || "ref") === "ref")
    .map(asset => ({ kind: "audios", asset, match: scoreOne(prompt, asset) }))
    .filter(item => item.match)
    .sort((a, b) => b.match.score - a.match.score);
  return [...imageMatches, ...audioMatches];
}
