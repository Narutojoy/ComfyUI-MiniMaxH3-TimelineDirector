function normalizeMatchText(value) {
  return String(value || "")
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[\/_.-]+/g, " ")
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
    const phraseIndex = (" " + normalizedPrompt + " ").indexOf(" " + term + " ");
    const index = phraseIndex >= 0
      ? Math.max(0, phraseIndex - 1)
      : !hasCjk && words.length > 0 && words.every(word => promptWords.has(word))
        ? Math.min(...words.map(word => normalizedPrompt.indexOf(word)).filter(value => value >= 0))
        : -1;
    if (index < 0) continue;
    const score = term.length + words.length * 4;
    if (!best || score > best.score) best = { score, term: rawTerm, index, confidence: 1, method: "exact" };
  }
  return best;
}

function editDistance(a, b) {
  if (Math.abs(a.length - b.length) > 2) return 3;
  let prev = Array.from({ length: b.length + 1 }, (_, i) => i);
  for (let i = 1; i <= a.length; i++) {
    const next = [i];
    for (let j = 1; j <= b.length; j++) {
      next[j] = Math.min(next[j - 1] + 1, prev[j] + 1, prev[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
    }
    prev = next;
  }
  return prev[b.length];
}

function fuzzyScore(referenceText, asset) {
  const normalizedReference = normalizeMatchText(referenceText);
  const referenceWords = [...new Set(normalizedReference.split(" ").filter(word => word.length >= 3))];
  let best = null;
  for (const rawTerm of termsFor(asset)) {
    const term = normalizeMatchText(rawTerm);
    if (/[\u3400-\u9fff]/.test(normalizedReference) && /[\u3400-\u9fff]/.test(term)) {
      const shorter = normalizedReference.length <= term.length ? normalizedReference : term;
      const longer = normalizedReference.length > term.length ? normalizedReference : term;
      let confidence = longer.includes(shorter) ? shorter.length / longer.length : 0;
      if (!confidence) {
        const grams = value => new Set(Array.from({ length: Math.max(0, value.length - 1) }, (_, index) => value.slice(index, index + 2)));
        const left = grams(normalizedReference), right = grams(term);
        const shared = [...left].filter(value => right.has(value)).length;
        confidence = left.size + right.size ? (2 * shared) / (left.size + right.size) : 0;
      }
      if (shorter.length >= 2 && confidence >= 0.32 && (!best || confidence > best.confidence)) {
        best = { score: Math.round(confidence * 100), confidence, term: rawTerm, index: 0, method: "fuzzy", isCjk: true, hitWords: [shorter] };
      }
      continue;
    }
    const candidateWords = [...new Set(term.split(" ").filter(word => word.length >= 3))];
    if (!candidateWords.length || !referenceWords.length) continue;
    const hits = [];
    for (const word of referenceWords) {
      let nearest = null;
      for (const candidate of candidateWords) {
        const distance = editDistance(word, candidate);
        const similarity = 1 - distance / Math.max(word.length, candidate.length);
        if (similarity >= 0.78 && (!nearest || similarity > nearest.similarity)) nearest = { word, candidate, similarity };
      }
      if (nearest) hits.push(nearest);
    }
    const exactHits = referenceWords.filter(word => candidateWords.includes(word));
    const hitCount = new Set([...exactHits, ...hits.map(hit => hit.word)]).size;
    if (hitCount < 2 && !(hitCount === 1 && referenceWords.length <= 2 && referenceWords.some(word => word.length >= 4) && exactHits.length === 1)) continue;
    const coverage = hitCount / referenceWords.length;
    const precision = hitCount / candidateWords.length;
    const score = (2 * coverage * precision) / Math.max(0.001, coverage + precision);
    if (!best || score > best.confidence) {
      best = {
        score: Math.round(score * 100),
        confidence: score,
        term: rawTerm,
        index: Math.max(0, normalizeMatchText(referenceText).indexOf(referenceWords[0])),
        method: "fuzzy",
        hitWords: [...exactHits, ...hits.map(hit => hit.word)]
      };
    }
  }
  return best;
}

function parseReferences(prompt) {
  const source = String(prompt || "");
  const refs = [];
  const pattern = /^\s*(Picture|Audio)\s+(\d+)\s*:\s*([\s\S]*?)(?=^\s*(?:Picture|Audio)\s+\d+\s*:|(?![\s\S]))/gim;
  let match;
  while ((match = pattern.exec(source))) {
    const body = match[3] || "";
    const readField = name => {
      const field = body.match(new RegExp("^\\s*" + name + "\\s*:\\s*(.+)$", "im"));
      return field ? field[1].trim() : "";
    };
    refs.push({
      kind: match[1].toLowerCase() === "picture" ? "images" : "audios",
      number: Number(match[2]),
      label: match[1] + " " + match[2],
      identity: readField("identity"),
      description: readField("description"),
      index: match.index
    });
  }
  return refs;
}

const REQUIREMENT_CUES = [
  { key: "character", label: "人物", patterns: /(?:\b(man|woman|boy|girl|person|people|character|driver|teacher|student|shopkeeper)\b|老板|人物|男人|女人|男孩|女孩|司机|教练|老师|学生|萧景珩|苏小满)/i },
  { key: "props", label: "道具", patterns: /(?:\b(car|sedan|vehicle|phone|mobile|sword|saber|ring|mirror|ruler|talisman|lamp|table|chair|washer|dryer|machine|prop|object)\b|道具|轿车|汽车|手机|宝剑|戒指|灵镜|玄尺|护符|灯|桌子|椅子|洗衣机)/i },
  { key: "scene", label: "场景", patterns: /(?:\b(room|interior|exterior|street|road|school|driving school|restaurant|shop|store|warehouse|parking lot|office)\b|场景|室内|室外|街道|道路|驾校|饭店|餐馆|商店|仓库|停车场|办公室)/i },
  { key: "audios", label: "参考音频", patterns: /(?:\b(voice|speaking|says|said|dialogue|dialog|narration|narrator|audio reference)\b|参考音频|说话|台词|旁白|声音)/i }
];

function legacyReport(prompt, images, audios) {
  const all = [
    ...(images || []).map(asset => ({ kind: "images", asset })),
    ...(audios || []).filter(asset => (asset.audioGroup || "ref") === "ref").map(asset => ({ kind: "audios", asset }))
  ];
  const matches = all
    .map(item => ({ ...item, match: scoreOne(prompt, item.asset) }))
    .filter(item => item.match)
    .sort((a, b) => a.match.index - b.match.index || b.match.score - a.match.score);
  const missing = REQUIREMENT_CUES
    .map(cue => ({ cue, hit: String(prompt || "").match(cue.patterns) }))
    .filter(item => item.hit)
    .filter(({ cue }) => !matches.some(item => cue.key === "character"
      ? item.kind === "images" && (item.asset.group || "character") === "character"
      : cue.key === "props"
        ? item.kind === "images" && item.asset.group === "props"
        : cue.key === "scene"
          ? item.kind === "images" && item.asset.group === "scene"
          : item.kind === "audios"))
    .map(({ cue, hit }) => ({ key: cue.key, label: cue.label, term: hit[0], reason: "提示词中出现“" + hit[0] + "”，但没有匹配到对应分类素材" }));
  return { matches, suggestions: [], missing, references: [], normalizedPrompt: normalizeMatchText(prompt) };
}

export function buildAssetMatchReport(prompt, images, audios) {
  const references = parseReferences(prompt);
  if (!references.length) return legacyReport(prompt, images, audios);

  const report = { matches: [], suggestions: [], missing: [], references: [], normalizedPrompt: normalizeMatchText(prompt) };
  const pools = {
    images: (images || []).map(asset => ({ kind: "images", asset })),
    audios: (audios || []).filter(asset => (asset.audioGroup || "ref") === "ref").map(asset => ({ kind: "audios", asset }))
  };
  for (const ref of references) {
    const pool = pools[ref.kind] || [];
    const identityText = ref.identity || "";
    const referenceText = [ref.identity, ref.description].filter(Boolean).join(" ");
    const exact = pool
      .map(item => ({ ...item, match: scoreOne(identityText || referenceText, item.asset) }))
      .filter(item => item.match)
      .sort((a, b) => b.match.score - a.match.score)[0];
    if (exact) {
      report.matches.push({ ...exact, reference: ref });
      report.references.push({ ...ref, status: "matched", asset: exact.asset, match: exact.match });
      continue;
    }

    const fuzzyInput = identityText || referenceText;
    let candidates = pool
      .map(item => ({ ...item, match: fuzzyScore(fuzzyInput, item.asset) }))
      .filter(item => item.match && item.match.confidence >= (item.match.isCjk ? 0.30 : 0.38))
      .sort((a, b) => b.match.confidence - a.match.confidence)
      .slice(0, 3);
    if (!candidates.length && identityText && ref.description) {
      candidates = pool
        .map(item => ({ ...item, match: fuzzyScore(referenceText, item.asset) }))
        .filter(item => item.match && item.match.confidence >= (item.match.isCjk ? 0.30 : 0.38))
        .sort((a, b) => b.match.confidence - a.match.confidence)
        .slice(0, 3);
    }
    candidates = candidates.map(item => ({ ...item, reference: ref }));
    report.suggestions.push(...candidates);
    const missing = {
      key: ref.kind,
      label: ref.label,
      term: ref.identity || ref.label,
      reason: ref.identity ? "没有找到与 identity 完全匹配的素材" : "引用缺少 identity，无法准确定位素材",
      reference: ref,
      candidates: candidates.map(item => ({ asset: item.asset, match: item.match }))
    };
    if (!candidates.length) report.missing.push(missing);
    report.references.push({ ...ref, status: candidates.length ? "suggested" : "missing", candidates: missing.candidates });
  }
  report.matches.sort((a, b) => a.reference.index - b.reference.index);
  report.suggestions.sort((a, b) => a.reference.index - b.reference.index || b.match.confidence - a.match.confidence);
  return report;
}

export function buildAssetMatches(prompt, images, audios) {
  const report = buildAssetMatchReport(prompt, images, audios);
  return [...report.matches, ...report.suggestions];
}
