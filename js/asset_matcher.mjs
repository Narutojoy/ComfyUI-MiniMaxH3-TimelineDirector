function normalizeMatchText(value) {
  return String(value || "")
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[\\/_.-]+/g, " ")
    .replace(/[^\\p{L}\\p{N}]+/gu, " ")
    .trim()
    .replace(/\\s+/g, " ");
}

function termsFor(asset) {
  const filename = String(asset?.file || "").split(/[\\\\/]/).pop() || "";
  const stem = filename.replace(/\\.[^.]+$/, "");
  const aliases = Array.isArray(asset?.matchAliases)
    ? asset.matchAliases
    : String(asset?.matchAliases || "").split(/[,，;；\\n]+/);
  return [...new Set([asset?.name, stem, ...aliases]
    .map(value => String(value || "").trim())
    .filter(Boolean))];
}

function scoreOne(prompt, asset) {
  const normalizedPrompt = normalizeMatchText(prompt);
  if (!normalizedPrompt) return null;
  let best = null;
  for (const rawTerm of termsFor(asset)) {
    const term = normalizeMatchText(rawTerm);
    if (term.length < 2) continue;
    const hasCjk = /[\\u3400-\\u9fff]/.test(term);
    const words = term.split(" ").filter(Boolean);
    const phraseIndex = normalizedPrompt.indexOf(term);
    const index = phraseIndex >= 0
      ? phraseIndex
      : !hasCjk && words.length > 0 && words.every(word => normalizedPrompt.split(" ").includes(word))
        ? Math.min(...words.map(word => normalizedPrompt.indexOf(word)).filter(value => value >= 0))
        : -1;
    if (index < 0) continue;
    const score = term.length + words.length * 4;
    if (!best || score > best.score) best = { score, term: rawTerm, index };
  }
  return best;
}

const REQUIREMENT_CUES = [
  { key: "character", label: "人物", patterns: /\\b(man|woman|boy|girl|person|people|character|driver|teacher|student|shopkeeper|老板|人物|男人|女人|男孩|女孩|司机|教练|老师|学生)\\b|萧景珩|苏小满/i },
  { key: "props", label: "道具", patterns: /\\b(car|sedan|vehicle|phone|mobile|sword|saber|sword|ring|mirror|ruler|talisman|lamp|table|chair|washer|dryer|machine|prop|object|道具|轿车|汽车|手机|宝剑|戒指|灵镜|玄尺|护符|灯|桌子|椅子|洗衣机)\\b/i },
  { key: "scene", label: "场景", patterns: /\\b(room|interior|exterior|street|road|school|driving school|restaurant|shop|store|warehouse|parking lot|office|场景|室内|室外|街道|道路|驾校|饭店|餐馆|商店|仓库|停车场|办公室)\\b/i },
  { key: "audios", label: "参考音频", patterns: /\\b(voice|speaking|says|said|dialogue|dialog|narration|narrator|audio reference|参考音频|说话|台词|旁白|声音)\\b/i }
];

export function buildAssetMatchReport(prompt, images, audios) {
  const all = [
    ...(images || []).map(asset => ({ kind: "images", asset })),
    ...(audios || []).filter(asset => (asset.audioGroup || "ref") === "ref").map(asset => ({ kind: "audios", asset }))
  ];
  const matches = all
    .map(item => ({ ...item, match: scoreOne(prompt, item.asset) }))
    .filter(item => item.match)
    .sort((a, b) => a.match.index - b.match.index || b.match.score - a.match.score);
  const normalizedPrompt = normalizeMatchText(prompt);
  const missing = REQUIREMENT_CUES
    .filter(cue => cue.patterns.test(String(prompt || "")))
    .filter(cue => !matches.some(item => cue.key === "character"
      ? item.kind === "images" && (item.asset.group || "character") === "character"
      : cue.key === "props"
        ? item.kind === "images" && item.asset.group === "props"
        : cue.key === "scene"
          ? item.kind === "images" && item.asset.group === "scene"
          : item.kind === "audios"))
    .map(cue => ({ key: cue.key, label: cue.label, reason: "提示词提到了此类内容，但没有匹配到对应分类素材" }));
  return { matches, missing, normalizedPrompt };
}

export function buildAssetMatches(prompt, images, audios) {
  return buildAssetMatchReport(prompt, images, audios).matches;
}
