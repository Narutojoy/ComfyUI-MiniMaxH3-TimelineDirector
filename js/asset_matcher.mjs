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

const GENERIC_MATCH_WORDS = new Set([
  "voice", "reference", "audio", "picture", "image", "identity", "ref",
  "the", "and", "for", "with", "from", "standing", "beside", "outside",
  "inside", "male", "female", "character", "person", "3d", "cgi", "ue5"
]);

function fuzzyScore(referenceText, asset) {
  const normalizedReference = normalizeMatchText(referenceText);
  const referenceWords = [...new Set(normalizedReference.split(" ").filter(word => word.length >= 3 && !GENERIC_MATCH_WORDS.has(word)))];
  let best = null;
  for (const rawTerm of termsFor(asset)) {
    const term = normalizeMatchText(rawTerm);
    const referenceHasCjk = /[\u3400-\u9fff]/.test(normalizedReference);
    const termHasCjk = /[\u3400-\u9fff]/.test(term);
    // Do not use edit-distance fuzzy matching across English and Chinese scripts.
    // A fixed edit-distance fallback can otherwise make a long Chinese filename
    // look like a 100% match for an unrelated English identity.
    if (referenceHasCjk !== termHasCjk) continue;
    if (referenceHasCjk && termHasCjk) {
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
    const candidateWords = [...new Set(term.split(" ").filter(word => word.length >= 3 && !GENERIC_MATCH_WORDS.has(word)))];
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


const SEMANTIC_DICTIONARY = [
  { en: "ruler", zh: ["尺", "尺子", "量尺"], weight: 3, group: "props" },
  { en: "jade", zh: ["玉", "玉石"], weight: 3, group: "props" },
  { en: "pendant", zh: ["玉佩", "吊坠", "挂坠", "佩饰"], weight: 2, group: "props" },
  { en: "talisman", zh: ["护符", "符", "符箓"], weight: 3, group: "props" },
  { en: "amulet", zh: ["护符", "玉佩"], weight: 3, group: "props" },
  { en: "sword", zh: ["剑", "宝剑"], weight: 3, group: "props" },
  { en: "ring", zh: ["戒", "戒指", "纳物戒"], weight: 3, group: "props" },
  { en: "mirror", zh: ["镜", "灵镜", "铜镜"], weight: 3, group: "props" },
  { en: "lamp", zh: ["灯", "灯盏", "油灯"], weight: 3, group: "props" },
  { en: "bronze", zh: ["青铜", "铜"], weight: 1, group: "props" },
  { en: "metal", zh: ["金属", "铜", "铁"], weight: 1, group: "props" },
  { en: "ancient", zh: ["古", "古代", "古老"], weight: 0.5, group: "props" },
  { en: "dormant form", zh: ["未觉醒", "沉睡形态"], weight: 1, group: "props" },
  { en: "dormant", zh: ["未觉醒", "沉睡"], weight: 0.7, group: "props" },
  { en: "food", zh: ["食物", "食品", "饭菜", "菜品", "菜肴", "食物组合"], weight: 3, group: "props" },
  { en: "foods", zh: ["食物", "食品", "饭菜", "菜品", "菜肴", "食物组合"], weight: 3, group: "props" },
  { en: "cups", zh: ["杯子", "茶杯", "杯具"], weight: 2, group: "props" },
  { en: "dishes", zh: ["餐具", "菜肴", "菜品", "盘碟"], weight: 2, group: "props" },
  { en: "tableware", zh: ["餐具", "杯具", "碗碟"], weight: 2, group: "props" },
  { en: "washer", zh: ["洗衣机"], weight: 3, group: "props" },
  { en: "dryer", zh: ["烘干机"], weight: 3, group: "props" },
  { en: "appliance", zh: ["家电", "电器"], weight: 2, group: "props" },
  { en: "phone", zh: ["手机", "电话"], weight: 3, group: "props" },
  { en: "car", zh: ["汽车", "轿车"], weight: 3, group: "props" },
  { en: "sedan", zh: ["轿车", "汽车"], weight: 3, group: "props" },
  { en: "driver s license", zh: ["驾驶证", "驾照"], weight: 3, group: "props" },
  { en: "drivers license", zh: ["驾驶证", "驾照"], weight: 3, group: "props" },
  { en: "driver license", zh: ["驾驶证", "驾照"], weight: 3, group: "props" },
  { en: "driving license", zh: ["驾驶证", "驾照"], weight: 3, group: "props" },
  { en: "license", zh: ["驾驶证", "驾照", "证件"], weight: 2, group: "props" },
  { en: "wine red", zh: ["酒红", "酒红色", "暗红"], weight: 1, group: "props" },
  { en: "burgundy", zh: ["酒红", "酒红色"], weight: 1, group: "props" },
  { en: "workshop", zh: ["维修店", "工作室", "工坊"], weight: 3, group: "scene" },
  { en: "repair shop", zh: ["维修店", "修理店"], weight: 3, group: "scene" },
  { en: "restaurant", zh: ["饭店", "餐馆", "餐厅", "农家乐", "乡村餐厅"], weight: 3, group: "scene" },
  { en: "farmhouse", zh: ["农家乐", "农家院", "农庄", "乡村餐厅", "农家乐外景"], weight: 3, group: "scene" },
  { en: "countryside", zh: ["乡村", "乡间", "农村", "田园"], weight: 1.5, group: "scene" },
  { en: "exterior", zh: ["外景", "室外", "外观"], weight: 2, group: "scene" },
  { en: "rustic", zh: ["乡村", "田园", "农家"], weight: 1, group: "scene" },
  { en: "wooden", zh: ["木制", "木质", "木屋", "木头"], weight: 0.5, group: "scene" },
  { en: "path", zh: ["小路", "乡间小路", "道路", "路径"], weight: 1, group: "scene" },
  { en: "warehouse", zh: ["仓库"], weight: 3, group: "scene" },
  { en: "driving school", zh: ["驾校"], weight: 3, group: "scene" },
  { en: "school", zh: ["学校", "驾校"], weight: 2, group: "scene" },
  { en: "owner", zh: ["老板", "店主", "餐厅老板", "饭店老板", "农家乐老板"], weight: 3, group: "character" },
  { en: "security", zh: ["保安", "安保", "保安人员"], weight: 3, group: "character" },
  { en: "captain", zh: ["队长", "保安队长", "主管"], weight: 2.5, group: "character" },
  { en: "guard", zh: ["保安", "门卫", "警卫"], weight: 3, group: "character" },
  { en: "delivery jacket", zh: ["外卖服", "配送服"], weight: 2, group: "character" },
  { en: "uniform", zh: ["制服", "工作服"], weight: 2, group: "character" },
  { en: "robe", zh: ["长袍", "道袍", "仙袍"], weight: 2, group: "character" },
  { en: "ponytail", zh: ["马尾", "高马尾"], weight: 1, group: "character" },
  { en: "voice", zh: ["声音", "语音"], weight: 2, group: "audios" },
  { en: "narration", zh: ["旁白", "解说"], weight: 3, group: "audios" },
  { en: "dialogue", zh: ["台词", "对白"], weight: 2, group: "audios" }
];

function expectedAssetGroup(referenceText, kind) {
  if (kind === "audios") return "audios";
  const source = normalizeMatchText(referenceText);
  if (!source) return null;
  if (/(?:^| )(owner|captain|security|guard|chef|man|woman|male|female|person|character|driver|teacher|student|shopkeeper)(?:$| )/.test(source) || /老板|店主|厨师|队长|保安|警卫|男人|女人/.test(source)) return "character";
  // Specific object/food terms outrank broad setting words such as farmhouse.
  if (/(?:^| )(food|foods|cup|cups|dish|dishes|tableware|bowl|plate|meal|car|sedan|vehicle|phone|sword|ring|mirror|ruler|talisman|lamp|table|chair|washer|dryer|machine)(?:$| )/.test(source) || /食物|食品|饭菜|菜品|菜肴|餐具|杯子|茶杯|杯具|碗|盘子|汽车|轿车|手机|宝剑|戒指|灵镜|玄尺|护符|灯|洗衣机/.test(source)) return "props";
  if (/(?:^| )(room|interior|exterior|street|road|school|restaurant|farmhouse|shop|store|warehouse|parking|office|entrance)(?:$| )/.test(source) || /室内|室外|外景|街道|道路|驾校|饭店|餐馆|农家乐|商店|仓库|办公室|入口/.test(source)) return "scene";
  return null;
}

function normalizedAssetGroup(asset, kind) {
  if (kind === "audios") return "audios";
  const raw = String(asset?.group || "character").toLowerCase();
  if (["scene", "environment", "location", "background"].includes(raw)) return "scene";
  if (["props", "prop", "object"].includes(raw)) return "props";
  return "character";
}

function semanticScore(referenceText, asset, kind) {
  const source = normalizeMatchText(referenceText);
  if (!source) return null;
  const assetText = normalizeMatchText(termsFor(asset).join(" "));
  if (!assetText) return null;
  const group = normalizedAssetGroup(asset, kind);
  const hits = [];
  let totalWeight = 0;
  let matchedWeight = 0;
  let coreHit = false;
  for (const entry of SEMANTIC_DICTIONARY) {
    if (!new RegExp("(?:^| )" + entry.en + "(?:$| )", "i").test(source)) continue;
    if (entry.group !== group) continue;
    if (entry.en === "dormant" && /(?:^| )dormant form(?:$| )/i.test(source)) continue;
    totalWeight += entry.weight;
    const found = entry.zh.find(term => assetText.includes(normalizeMatchText(term)));
    if (found) {
      matchedWeight += entry.weight;
      if (entry.weight >= 2) coreHit = true;
      hits.push(entry.en + "→" + found);
    }
  }
  if (!hits.length || !coreHit || totalWeight <= 0) return null;
  const confidence = Math.min(0.96, matchedWeight / totalWeight * 0.82 + Math.min(hits.length, 2) * 0.08);
  return {
    score: Math.round(confidence * 100),
    confidence,
    term: hits.join("、"),
    index: 0,
    method: "semantic",
    hitWords: hits
  };
}

function translationScore(translatedText, asset) {
  const stripGeneric = value => {
    let text = normalizeMatchText(value).replace(/\s+/g, "");
    for (const word of ["背景描述", "古董", "古代", "古老", "酒红色", "酒红", "银色", "金色", "红色", "黑色", "白色", "蓝色", "绿色", "黄色", "金属", "铜制", "木制", "道具", "物品", "卡片", "一张", "一个", "真实的"]) {
      text = text.split(word).join("");
    }
    return text;
  };
  const source = stripGeneric(translatedText);
  if (!source || !/[\u3400-\u9fff]/.test(source)) return null;
  let best = null;
  for (const rawTerm of termsFor(asset)) {
    const term = stripGeneric(rawTerm);
    if (term.length < 2 || !/[\u3400-\u9fff]/.test(term)) continue;
    let common = 0;
    const direct = source.includes(term) || term.includes(source);
    if (source.includes(term)) common = term.length;
    else if (term.includes(source)) common = source.length;
    else {
      let previous = new Array(term.length + 1).fill(0);
      for (let i = 1; i <= source.length; i++) {
        const current = new Array(term.length + 1).fill(0);
        for (let j = 1; j <= term.length; j++) {
          if (source[i - 1] === term[j - 1]) {
            current[j] = previous[j - 1] + 1;
            common = Math.max(common, current[j]);
          }
        }
        previous = current;
      }
    }
    const confidence = common / Math.min(source.length, term.length);
    if (common >= (direct ? 2 : 3) && confidence >= 0.45 && (!best || confidence > best.confidence)) {
      best = {
        score: Math.round(confidence * 100),
        confidence: Math.min(0.94, direct ? Math.max(0.88, confidence) : confidence),
        term: "云端翻译：" + translatedText + " → " + rawTerm,
        index: 0,
        method: "translation",
        hitWords: [rawTerm]
      };
    }
  }
  return best;
}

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

export function buildAssetMatchReport(prompt, images, audios, translations = {}) {
  const references = parseReferences(prompt);
  if (!references.length) return legacyReport(prompt, images, audios);

  const report = { matches: [], suggestions: [], missing: [], references: [], normalizedPrompt: normalizeMatchText(prompt) };
  const pools = {
    images: (images || []).map(asset => ({ kind: "images", asset })),
    audios: (audios || []).filter(asset => (asset.audioGroup || "ref") === "ref").map(asset => ({ kind: "audios", asset }))
  };
  for (const ref of references) {
    const identityText = ref.identity || "";
    const expectedGroup = expectedAssetGroup(identityText || ref.description, ref.kind);
    const pool = (pools[ref.kind] || []).filter(item => !expectedGroup || normalizedAssetGroup(item.asset, item.kind) === expectedGroup);
    // An explicit identity is authoritative. Do not let names mentioned only
    // in the description (for example "beside Xiao Jingheng" or "Picture 5")
    // steal this reference. Description fallback is allowed only when identity is absent.
    const referenceText = identityText || ref.description || "";
    const exact = pool
      .map(item => {
        const identityMatch = identityText ? scoreOne(identityText, item.asset) : null;
        const descriptionMatch = identityText ? null : scoreOne(ref.description, item.asset);
        return { ...item, match: identityMatch || descriptionMatch };
      })
      .filter(item => item.match)
      .sort((a, b) => b.match.score - a.match.score)[0];
    if (exact) {
      report.matches.push({ ...exact, reference: ref });
      report.references.push({ ...ref, status: "matched", asset: exact.asset, match: exact.match });
      continue;
    }

    const fuzzyInput = identityText || ref.description || "";
    const fuzzyCandidates = pool
      .map(item => ({ ...item, match: fuzzyScore(fuzzyInput, item.asset) }))
      .filter(item => item.match && item.match.confidence >= (item.match.isCjk ? 0.30 : 0.38))
      .sort((a, b) => b.match.confidence - a.match.confidence);
    const semanticCandidates = pool
      .map(item => ({ ...item, match: semanticScore(identityText || ref.description || "", item.asset, item.kind) }))
      .filter(item => item.match && item.match.confidence >= 0.28)
      .sort((a, b) => b.match.confidence - a.match.confidence);
    const translationRecord = translations && typeof translations === "object"
      ? translations[normalizeMatchText(identityText)]
      : null;
    const translatedText = typeof translationRecord === "string"
      ? translationRecord
      : [translationRecord?.translated, translationRecord?.context_translated].filter(Boolean).join(" ");
    const translationCandidates = translatedText
      ? pool.map(item => ({ ...item, match: translationScore(translatedText, item.asset) }))
        .filter(item => item.match)
        .sort((a, b) => b.match.confidence - a.match.confidence)
      : [];
    const uniqueCandidates = new Map();
    for (const item of [...fuzzyCandidates, ...semanticCandidates, ...translationCandidates]) {
      const key = String(item.asset.id ?? item.asset.file ?? item.asset.name);
      const previous = uniqueCandidates.get(key);
      if (!previous || item.match.confidence > previous.match.confidence) uniqueCandidates.set(key, item);
    }
    const candidates = [...uniqueCandidates.values()]
      .sort((a, b) => b.match.confidence - a.match.confidence)
      .slice(0, 3)
      .map(item => ({ ...item, reference: ref }));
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
