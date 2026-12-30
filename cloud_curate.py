#!/usr/bin/env python3
"""
雲端自動化癌症研究抓取與 Gemini API 專業知識編譯腳本 (供 GitHub Actions 每日 08:00 執行)
- 嚴格對齊「Today Oncology IG Posts」與「IG Curator Dashboard」之黃金品質標準
- 透過原文頁 DOI 擷取 + Crossref 官方 API 驗證確切期刊 Reference（作者、篇名、期刊、年份、DOI）
- 使用 Gemini responseSchema 強制鎖定 4 張圖卡結構（cover / points / points / takeaway），杜絕格式跑掉
"""
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from fetch_and_curate import fetch_latest_rss_articles, enrich_article_reference

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()

# 若使用者直接把 Anthropic API Key (sk-ant-...) 貼在 GEMINI_API_KEY 欄位，自動識別切換為 Claude Sonnet 5.5！
if not ANTHROPIC_API_KEY and GEMINI_API_KEY.startswith("sk-ant-"):
    ANTHROPIC_API_KEY = GEMINI_API_KEY

CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
CLAUDE_FALLBACK_MODELS = [
    CLAUDE_MODEL,
    "claude-sonnet-5-5",
    "claude-sonnet-4-5-20250929",
    "claude-3-7-sonnet-latest",
]

# Google AI Studio 最強旗艦推理模型為 gemini-4-argon，其次依序為 gemini-3.8-flash、gemini-2.5-pro、gemini-2.5-flash。
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-4-argon")
FALLBACK_MODELS = [
    GEMINI_MODEL,
    "gemini-4-argon",
    "gemini-3.8-flash",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
]

MIN_POSTS = 5  # 每日須產出的貼文數


class BillingError(RuntimeError):
    """專案層級的計費/額度錯誤（HTTP 402），換任何模型都無效。"""

BANNED_PHRASES = [
    "往左滑", "左滑", "歡迎留言", "留言分享", "收藏＋分享", "收藏", "追蹤我們", "按讚", "小盒子",
    "主治醫師", "諮詢醫師", "請教醫師", "與醫師討論", "建議定期篩檢", "尋求醫療建議",
]

PALETTES = [
    ("#0F766E", "#14B8A6"),
    ("#1D4ED8", "#3B82F6"),
    ("#6D28D9", "#8B5CF6"),
    ("#B45309", "#F59E0B"),
    ("#BE123C", "#F43F5E"),
]

SYSTEM_PROMPT = """你是一位頂尖的腫瘤學（Oncology）學術編譯專家，專門為專業醫療知識社群撰寫「Today Oncology IG Posts」等級的高深度繁體中文（台灣醫學慣用語）研究解析與 1080x1350 輪播圖卡。

請從候選清單中，挑選最具臨床突破性或基礎腫瘤學價值的癌症研究，**以肺癌為主**：
- **癌別比例**：候選清單的 `is_lung` 標示是否為肺癌。請選 4 則 `is_lung` 為 true 的研究，並排在最前面；其餘 2 則選自其他癌別，且兩則癌別不可相同。肺癌候選不足時才以其他癌別補足。
- **優先順序**：第三期或會改變臨床實務的試驗 ＞ 第二期試驗 ＞ 生物標記、抗藥性或新機制研究 ＞ 其他。綜述與新聞稿僅在沒有合適的原始研究時選用。
- **優先納入近期六大國際腫瘤醫學會議公布之重要研究**：**ASCO**（美國臨床腫瘤學會）、**ESMO**（歐洲腫瘤內科學會）、**AACR**（美國癌症研究協會）、**WCLC**（世界肺癌大會 / IASLC）、**SITC**（癌症免疫治療學會）、**SABCS**（聖安東尼奧乳癌研討會）及其官方旗艦期刊（*JCO*、*Annals of Oncology*、*Cancer Discovery*、*JTO*、*JITC*、*Clinical Cancer Research*）。
- 同時搭配 NCI、ScienceDaily、Medscape 等權威醫藥網站中具 verified_reference 的重大臨床試驗、免疫/標靶新機制、液態切片/生物標記或抗藥性演化研究。
- 若該研究源自上述醫學會議（如 ASCO、ESMO、AACR、WCLC、SITC、SABCS），請於第 1 張圖卡的 `tag` 或 `meta_badge` 以及貼文首段明確標示會議名稱（例如：`ASCO 臨床研究更新`、`WCLC 晚期肺癌數據`、`SABCS 乳癌標靶突破`）。

【黃金品質標準（必須 100% 對齊以下範例之深度與格式）】
1. **分類標籤 (`category`)**：必須為精準的 4～6 字腫瘤學次領域（例如：`mRNA 癌症疫苗`、`液態切片檢測`、`抗藥性演化`、`細胞工程免疫`、`腫瘤微環境`、`單細胞預後模型`），**嚴禁填寫籠統的 `Oncology` 或 `癌症研究`**。
2. **第 1 張封面圖卡 (`cover`)**：
   - `tag`：6～10 字研究性質（如 `臨床三期研究更新`、`分子診斷研究`、`演化腫瘤學研究`、`細胞免疫工程`）。
   - `headline`：必須以 `\\n` 分成 **3 行**，每行 8～13 字，直接點出核心療法/機制與量化成果（例如：`個人化 mRNA 癌症疫苗\\n降低高風險黑色素瘤\\n復發與死亡風險達 42%`）。
   - `subheadline`：22～34 字專業副標題（例如：`mRNA-4157 (V940) 合併 PD-1 抑制劑之術後輔助治療研究解析`）。
   - `meta_badge`：14～22 字研究屬性（例如：`研究設計：多中心隨機對照臨床試驗` 或 `研究焦點：非小細胞肺癌 (NSCLC) 生物標記`）。
3. **第 2 張機制圖卡 (`points_mechanism`) 與第 3 張數據圖卡 (`points_data`)**：
   - `tag`：4～6 字（如 `分子機制`、`評估限制`、`臨床數據`、`研究數據`、`實驗驗證`）。
   - `headline`：以 `\\n` 分成 **2 行**（每行 9～14 字），提出具體科學問題或核心結論（例如：`個人化新抗原疫苗\\n如何精準誘導抗腫瘤免疫？`）。
   - `points`：固定 **3 點**，每一點都**必須以「四至六字專有名詞小標：」開頭**，後接 28～42 字的具體分子機制或實驗/臨床數據說明！
     範例：
     - `"基因體比對：對患者切除之腫瘤進行全外顯子定序，鑑定多達 34 種特異性突變新抗原"`
     - `"序列編碼：將新抗原序列編碼至單一 mRNA 分子中，轉譯後由樹突細胞呈現予免疫系統"`
     - `"T 細胞擴增：專一性活化 CD4+ 與 CD8+ T 細胞，針對微量殘存癌細胞建立免疫記憶"`
4. **第 4 張總結圖卡 (`takeaway`)**：
   - `tag`：固定為 `學術意義與展望` 或 `臨床轉譯意義`。
   - `headline`：以 `\\n` 分成 **2 行**（每行 9～14 字），凝練出領域典範轉移（例如：`從廣譜免疫激活邁向\\n個體化新抗原精準標靶`）。
   - `summary`：65～95 字深度學術與臨床轉譯意義總結。
   - `cta`：必須以 `後續觀察：` 開頭（30～42 字），指出下一階段值得關注的科學指標或臨床終點（例如：`後續觀察：非小細胞肺癌與胰臟癌三期試驗之整體存活期（OS）數據`）。
5. **IG 專業貼文內文 (`body`)**：
   - 第一行必須為 `【具高度專業資訊量之研究標題】`
   - 第一段完整敘述研究發表機構/期刊、研究對象與核心發現（附英文專有名詞與縮寫括號對照，如 `循環腫瘤 DNA（ctDNA）`、`無惡化存活期（PFS）`）。
   - 第二段以 `■ 核心作用機制：` 或 `■ 研究核心發現：` 為小標，下列 `1.`、`2.`、`3.` 三點，每點皆以「專有名詞小標：」開頭深入剖析。
   - 第三段（選填）以 `■ 臨床轉譯與研究展望：` 簡述跨癌種或未來應用。
   - **不要在 `body` 裡自己寫參考文獻或 DOI**（系統會自動將經過 Crossref 驗證的確切 `■ 資料來源 (References)：` 附加在最後一段）。
6. **嚴格禁令**：
   - 嚴禁任何推銷或社群互動語（不可出現「往左滑、歡迎留言、收藏＋分享、追蹤我們」）。
   - 嚴禁任何對個人的醫療建議（不可出現「與主治醫師討論評估、建議定期篩檢」）。
   - 嚴禁編造候選資料中未提及的數據。
"""

RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "required": ["posts"],
    "properties": {
        "posts": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "required": [
                    "source_index", "category", "body", "hashtags",
                    "cover", "points_mechanism", "points_data", "takeaway"
                ],
                "properties": {
                    "source_index": {"type": "INTEGER"},
                    "category": {"type": "STRING"},
                    "body": {"type": "STRING"},
                    "hashtags": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "cover": {
                        "type": "OBJECT",
                        "required": ["tag", "headline", "subheadline", "meta_badge"],
                        "properties": {
                            "tag": {"type": "STRING"},
                            "headline": {"type": "STRING"},
                            "subheadline": {"type": "STRING"},
                            "meta_badge": {"type": "STRING"},
                        },
                    },
                    "points_mechanism": {
                        "type": "OBJECT",
                        "required": ["tag", "headline", "points"],
                        "properties": {
                            "tag": {"type": "STRING"},
                            "headline": {"type": "STRING"},
                            "points": {"type": "ARRAY", "items": {"type": "STRING"}},
                        },
                    },
                    "points_data": {
                        "type": "OBJECT",
                        "required": ["tag", "headline", "points"],
                        "properties": {
                            "tag": {"type": "STRING"},
                            "headline": {"type": "STRING"},
                            "points": {"type": "ARRAY", "items": {"type": "STRING"}},
                        },
                    },
                    "takeaway": {
                        "type": "OBJECT",
                        "required": ["tag", "headline", "summary", "cta"],
                        "properties": {
                            "tag": {"type": "STRING"},
                            "headline": {"type": "STRING"},
                            "summary": {"type": "STRING"},
                            "cta": {"type": "STRING"},
                        },
                    },
                },
            },
        }
    },
}


CLAUDE_INPUT_SCHEMA = {
    "type": "object",
    "required": ["posts"],
    "properties": {
        "posts": {
            "type": "array",
            "items": {
                "type": "object",
                "required": [
                    "source_index", "category", "body", "hashtags",
                    "cover", "points_mechanism", "points_data", "takeaway"
                ],
                "properties": {
                    "source_index": {"type": "integer"},
                    "category": {"type": "string"},
                    "body": {"type": "string"},
                    "hashtags": {"type": "array", "items": {"type": "string"}},
                    "cover": {
                        "type": "object",
                        "required": ["tag", "headline", "subheadline", "meta_badge"],
                        "properties": {
                            "tag": {"type": "string"},
                            "headline": {"type": "string"},
                            "subheadline": {"type": "string"},
                            "meta_badge": {"type": "string"},
                        },
                    },
                    "points_mechanism": {
                        "type": "object",
                        "required": ["tag", "headline", "points"],
                        "properties": {
                            "tag": {"type": "string"},
                            "headline": {"type": "string"},
                            "points": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                    "points_data": {
                        "type": "object",
                        "required": ["tag", "headline", "points"],
                        "properties": {
                            "tag": {"type": "string"},
                            "headline": {"type": "string"},
                            "points": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                    "takeaway": {
                        "type": "object",
                        "required": ["tag", "headline", "summary", "cta"],
                        "properties": {
                            "tag": {"type": "string"},
                            "headline": {"type": "string"},
                            "summary": {"type": "string"},
                            "cta": {"type": "string"},
                        },
                    },
                },
            },
        }
    },
}


def call_claude(candidates: list, today_str: str) -> dict:
    """使用 Anthropic Claude Sonnet 5.5 進行腫瘤學研究編譯（透過 Tool Use 強制鎖定 JSON Schema）"""
    user_content = (
        f"今日日期：{today_str}\n"
        f"以下為今日抓取並附帶原文頁面摘錄與驗證出處之國際醫藥網站癌症研究候選清單：\n"
        f"{json.dumps(candidates, ensure_ascii=False, indent=2)}\n\n"
        "請嚴格依照黃金品質標準，挑選 6 則不同 source_index 的研究（系統將取前 5 則最完整者發布），"
        "並呼叫 emit_curated_posts 工具輸出結構化 JSON。"
    )
    models_to_try = []
    for m in CLAUDE_FALLBACK_MODELS:
        if m and m not in models_to_try:
            models_to_try.append(m)

    last_err = None
    for model_name in models_to_try:
        payload = {
            "model": model_name,
            "max_tokens": 8192,
            "temperature": 0.2,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_content}],
            "tools": [
                {
                    "name": "emit_curated_posts",
                    "description": "輸出符合 Today Oncology IG Posts 黃金品質標準之 4 張輪播圖卡與專業貼文結構化資料",
                    "input_schema": CLAUDE_INPUT_SCHEMA,
                }
            ],
            "tool_choice": {"type": "tool", "name": "emit_curated_posts"},
        }
        body_bytes = json.dumps(payload).encode("utf-8")
        for attempt in range(1, 3):
            try:
                print(f"🤖 呼叫 Claude 模型：{model_name} (第 {attempt} 次嘗試)...")
                req = urllib.request.Request(
                    "https://api.anthropic.com/v1/messages",
                    data=body_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "x-api-key": ANTHROPIC_API_KEY,
                        "anthropic-version": "2023-06-01",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=180) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
                for block in result.get("content", []):
                    if block.get("type") == "tool_use" and isinstance(block.get("input"), dict):
                        return block["input"]
                raise ValueError("Claude 回傳結構中未找到 tool_use 區塊")
            except urllib.error.HTTPError as he:
                err_body = ""
                try:
                    err_body = he.read().decode("utf-8", errors="ignore")[:300]
                except Exception:
                    pass
                last_err = f"HTTP {he.code} on {model_name}: {err_body}"
                print(f"[WARN] {last_err}")
                if he.code in (400, 401, 403, 404):
                    if "credit balance is too low" in err_body.lower():
                        raise BillingError(last_err)
                    break
                time.sleep(4 * attempt)
            except Exception as exc:
                last_err = f"{type(exc).__name__} on {model_name}: {exc}"
                print(f"[WARN] {last_err}")
                time.sleep(3 * attempt)

    raise RuntimeError(f"所有 Claude 模型嘗試皆失敗，最後錯誤：{last_err}")


def describe_gemini_response(result: dict) -> str:
    """摘要 Gemini 的原始回應，失敗時寫入執行紀錄以便查原因"""
    cand = (result.get("candidates") or [{}])[0]
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    return (
        f"finishReason={cand.get('finishReason')}, promptFeedback={result.get('promptFeedback')}, "
        f"usage={result.get('usageMetadata')}, 回應長度={len(text)}, 開頭={text[:300]!r}"
    )


def call_gemini(candidates: list, today_str: str, articles: list) -> dict:
    """依序嘗試各模型，直到取得至少 MIN_POSTS 則有效貼文；全部不足時回傳有效貼文最多的一次"""
    user_content = (
        f"今日日期：{today_str}\n"
        f"以下為今日抓取並附帶原文頁面摘錄與驗證出處之國際醫藥網站癌症研究候選清單：\n"
        f"{json.dumps(candidates, ensure_ascii=False, indent=2)}\n\n"
        "請嚴格依照黃金品質標準，挑選 6 則不同 source_index 的研究（系統將取前 5 則最完整者發布），輸出 JSON。"
    )
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"parts": [{"text": user_content}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 16384,
            "responseMimeType": "application/json",
            "responseSchema": RESPONSE_SCHEMA,
        },
    }
    body_bytes = json.dumps(payload).encode("utf-8")
    last_err = None
    best, best_count = None, 0

    # 依序嘗試主力模型與備援模型（解決免費額度 429 或尖峰時段 503 Overloaded 導致中斷的問題）
    models_to_try = []
    for m in FALLBACK_MODELS:
        if m and m not in models_to_try:
            models_to_try.append(m)

    for model_name in models_to_try:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:generateContent?key={GEMINI_API_KEY}"
        )
        for attempt in range(1, 3):
            result = None
            try:
                print(f"🤖 呼叫 Gemini 模型：{model_name} (第 {attempt} 次嘗試)...")
                req = urllib.request.Request(
                    url,
                    data=body_bytes,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=180) as resp:
                    result = json.loads(resp.read().decode("utf-8"))
                candidates_list = result.get("candidates", [])
                if not candidates_list:
                    raise ValueError("Gemini 回傳結構中無候選內容 candidates")
                parts = candidates_list[0].get("content", {}).get("parts", [])
                text = "".join(p.get("text", "") for p in parts if "text" in p and not p.get("thought")).strip()
                if not text:
                    text = "".join(p.get("text", "") for p in parts if "text" in p).strip()
                if not text:
                    raise ValueError("Gemini 回傳之 text 內容為空")
                if text.startswith("```"):
                    text = re.sub(r"^```(?:json)?\s*", "", text)
                    text = re.sub(r"\s*```$", "", text)
                curated = json.loads(text.strip())
                # 回應格式正確但貼文不足（例如空清單）也視為失敗，重試或換下一個模型
                count = len(pick_valid_posts(curated, articles))
                if count >= MIN_POSTS:
                    return curated
                if count > best_count:
                    best, best_count = curated, count
                raise ValueError(f"有效貼文僅 {count} 則，未達 {MIN_POSTS} 則標準")
            except urllib.error.HTTPError as he:
                err_body = ""
                try:
                    err_body = he.read().decode("utf-8", errors="ignore")[:300]
                except Exception:
                    pass
                last_err = f"HTTP {he.code} on {model_name}: {err_body}"
                print(f"[WARN] {last_err}")
                if he.code == 402:
                    # 預付額度用完是整個專案的問題，換模型或重試都沒有用
                    if best:
                        return best
                    raise BillingError(last_err)
                if he.code in (400, 403, 404):
                    # 模型不存在 / Key 無效：重試無意義，直接換下一個模型
                    break
                time.sleep(4 * attempt)
            except Exception as exc:
                last_err = f"{type(exc).__name__} on {model_name}: {exc}"
                print(f"[WARN] {last_err}")
                if isinstance(result, dict):
                    print(f"[WARN] Gemini 回應摘要：{describe_gemini_response(result)}")
                time.sleep(3 * attempt)

    if best:
        print(f"ℹ️ 所有 Gemini 模型皆未達 {MIN_POSTS} 則，採用有效貼文最多的一次（{best_count} 則）")
        return best
    raise RuntimeError(f"所有 Gemini 模型嘗試皆失敗，最後錯誤：{last_err}")


def scrub(text: str, keep_line: bool = False) -> str:
    if not text:
        return ""
    if keep_line:
        cleaned = str(text)
        for b in BANNED_PHRASES:
            cleaned = cleaned.replace(b, "")
        return cleaned.strip()
    lines = []
    for line in str(text).split("\n"):
        sentences = re.split(r"(?<=[。！？!?])", line)
        kept = [s for s in sentences if not any(b in s for b in BANNED_PHRASES)]
        lines.append("".join(kept))
    return "\n".join(lines).strip()


def build_references(article: dict) -> str:
    refs = []
    if article.get("verified_reference"):
        refs.append(article["verified_reference"])
    refs.append(f"{article['source_name']}. {article['title']}. {article['url']}")
    return "\n".join(f"{i}. {r}" for i, r in enumerate(refs, 1))


def assemble_post(raw: dict, article: dict, n: int) -> dict:
    footer = article.get("footer_citation") or f"資料來源：{article['source_name']}"
    cover = raw["cover"]
    pm = raw["points_mechanism"]
    pd = raw["points_data"]
    tk = raw["takeaway"]

    slides = [
        {
            "slide_num": 1,
            "type": "cover",
            "tag": scrub(cover.get("tag", "重點研究解析"), keep_line=True),
            "headline": scrub(cover.get("headline", ""), keep_line=True),
            "subheadline": scrub(cover.get("subheadline", ""), keep_line=True),
            "meta_badge": scrub(cover.get("meta_badge", ""), keep_line=True) or f"研究來源：{article['source_name']}",
            "footer": footer,
        },
        {
            "slide_num": 2,
            "type": "points",
            "tag": scrub(pm.get("tag", "分子機制"), keep_line=True),
            "headline": scrub(pm.get("headline", ""), keep_line=True),
            "points": [scrub(p, keep_line=True) for p in (pm.get("points") or []) if scrub(p, keep_line=True)][:3],
            "footer": footer,
        },
        {
            "slide_num": 3,
            "type": "points",
            "tag": scrub(pd.get("tag", "關鍵數據"), keep_line=True),
            "headline": scrub(pd.get("headline", ""), keep_line=True),
            "points": [scrub(p, keep_line=True) for p in (pd.get("points") or []) if scrub(p, keep_line=True)][:3],
            "footer": footer,
        },
        {
            "slide_num": 4,
            "type": "takeaway",
            "tag": scrub(tk.get("tag", "學術意義與展望"), keep_line=True),
            "headline": scrub(tk.get("headline", ""), keep_line=True),
            "summary": scrub(tk.get("summary", "")),
            "cta": scrub(tk.get("cta", ""), keep_line=True),
            "footer": footer,
        },
    ]

    for s in slides:
        if not s["headline"]:
            s["headline"] = article["title"][:24]
        if s["type"] == "points":
            while len(s["points"]) < 3:
                s["points"].append(f"重點延伸：{article.get('summary', article['title'])[:36]}")

    hashtags = " ".join(
        h if h.startswith("#") else "#" + h
        for h in (raw.get("hashtags") or ["#腫瘤學", "#癌症研究", "#精準醫學"])
    )
    body = scrub(raw.get("body", ""))
    body = re.split(r"■\s*資料來源|參考文獻|References", body)[0].strip()
    caption = f"{body}\n\n■ 資料來源 (References)：\n{build_references(article)}\n\n{hashtags}"

    theme, accent = PALETTES[(n - 1) % len(PALETTES)]
    return {
        "id": f"post-{n}",
        "selected": True,
        "category": scrub(raw.get("category", "")) or "腫瘤學研究",
        "source_name": article["source_name"],
        "source_url": article["url"],
        "original_title": article["title"],
        "theme_color": theme,
        "accent_color": accent,
        "caption": caption,
        "slides": slides,
    }


def pick_valid_posts(result: dict, articles: list) -> list:
    """取出編號有效、不重複且格式完整的貼文，回傳 (raw, article) 清單"""
    picked, used = [], set()
    for raw in result.get("posts") or []:
        idx = raw.get("source_index")
        if not isinstance(idx, int):
            continue
        # 相容 1-based 與 0-based 索引
        if idx not in range(len(articles)) and (idx - 1) in range(len(articles)):
            idx = idx - 1
        if idx in used or idx not in range(len(articles)):
            continue
        try:
            assemble_post(raw, articles[idx], 1)  # 先確認格式完整
            picked.append((raw, articles[idx]))
            used.add(idx)
        except Exception as exc:
            print(f"[WARN] 略過一則格式不符的貼文：{exc}")
    return picked


def write_outputs(base_dir: str, data: dict):
    for rel in ["data/daily_posts.json", "docs/data/daily_posts.json"]:
        path = os.path.join(base_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


def sync_existing(base_dir: str):
    src = os.path.join(base_dir, "data", "daily_posts.json")
    dst = os.path.join(base_dir, "docs", "data", "daily_posts.json")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(src, "r", encoding="utf-8") as fi, open(dst, "w", encoding="utf-8") as fo:
        fo.write(fi.read())


LUNG_RE = re.compile(r"\blung\b|\bNSCLC\b|\bSCLC\b|肺癌", re.I)
LUNG_TARGET = 3       # 每日 5 則中的肺癌篇數
LUNG_CANDIDATES = 7   # 送入 AI 的 10 則候選中，肺癌最多幾則


def is_lung(article: dict) -> bool:
    """以標題判斷是否為肺癌研究（摘要常順帶提到肺癌，不列入判斷）"""
    return bool(LUNG_RE.search(article.get("title", "")))


def mix_by_cancer(items: list, total: int, lung_quota: int, get_article=lambda x: x) -> list:
    """依原順序取 lung_quota 則肺癌＋其餘癌別；任一方不足時由另一方補足，肺癌排在前面"""
    lung = [x for x in items if is_lung(get_article(x))]
    other = [x for x in items if not is_lung(get_article(x))]
    n_lung = min(len(lung), max(lung_quota, total - len(other)))
    return lung[:n_lung] + other[:total - n_lung]


def load_seen_titles(base_dir: str) -> dict:
    # 用 dict 保留先後順序（set 無順序，截取「最近 N 篇」時會隨機丟失紀錄）
    seen = {}
    for rel in ["data/seen_history.json", "data/daily_posts.json", "docs/data/daily_posts.json"]:
        p = os.path.join(base_dir, rel)
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    for post in d.get("posts", []):
                        if post.get("original_title"):
                            seen[post["original_title"].strip().lower()] = True
                    for t in d.get("titles", []):
                        seen[str(t).strip().lower()] = True
            except Exception:
                pass
    return seen


def save_seen_titles(base_dir: str, seen: dict, new_posts: list):
    for p in new_posts:
        if p.get("original_title"):
            key = p["original_title"].strip().lower()
            seen.pop(key, None)
            seen[key] = True
    hist_path = os.path.join(base_dir, "data", "seen_history.json")
    os.makedirs(os.path.dirname(hist_path), exist_ok=True)
    # 保留最近 300 篇（約 60 天）紀錄，避免重複挑選
    recent_list = list(seen)[-300:]
    with open(hist_path, "w", encoding="utf-8") as f:
        json.dump({"titles": recent_list}, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    base_dir = os.path.dirname(os.path.abspath(__file__))
    tz = datetime.timezone(datetime.timedelta(hours=8))
    now = datetime.datetime.now(tz)
    today_str = now.strftime("%Y-%m-%d")

    if not GEMINI_API_KEY and not ANTHROPIC_API_KEY:
        print("ℹ️ 未提供 GEMINI_API_KEY 或 ANTHROPIC_API_KEY，保留現有黃金標準資料並同步至 docs/data/daily_posts.json")
        sync_existing(base_dir)
        sys.exit(0)

    seen_titles = load_seen_titles(base_dir)
    all_articles = fetch_latest_rss_articles(max_per_source=6)
    fresh_articles = [
        a for a in all_articles
        if a.get("title", "").strip().lower() not in seen_titles
    ]
    # 若未看過的新文章夠多（>= 8 篇），優先只從全新文章挑選，確保同一天多次執行也會換一批新文章！
    articles = fresh_articles if len(fresh_articles) >= 8 else all_articles
    print(f"已抓取 {len(all_articles)} 則最新癌症外電（其中未曾發布之全新研究 {len(fresh_articles)} 則），開始擷取原文期刊出處…")

    # 優先排序：具備 ASCO/ESMO 等醫學會議標記或已驗證期刊出處者排在最前面，精選前 10 則送入 Gemini，大幅降低 Payload 體積與避免超時
    def _rank_article(a):
        name = a.get("source_name", "")
        # Google News 的來源名稱也含學會縮寫，但內容是新聞，不視為學會研究
        is_congress = "News" not in name and any(
            c in name for c in ["ASCO", "ESMO", "AACR", "WCLC", "SITC", "SABCS", "肺癌"])
        has_ref = bool(a.get("verified_reference"))
        return (is_congress, has_ref, -a["_nth"])

    articles = [enrich_article_reference(a) for a in articles]
    # 各來源輪流入選（先取每個來源的第 1 則，再取第 2 則…），避免單一來源占滿名額
    per_source = {}
    for a in articles:
        a["_nth"] = per_source[a["source_name"]] = per_source.get(a["source_name"], 0) + 1
    articles.sort(key=_rank_article, reverse=True)
    articles = mix_by_cancer(articles, 10, LUNG_CANDIDATES)
    print(f"候選中肺癌 {sum(is_lung(a) for a in articles)} 則")
    verified = sum(1 for a in articles if a.get("verified_reference"))
    print(f"已精選 {len(articles)} 則高品質候選研究（其中 {verified} 則取得經驗證的期刊出處），準備進行 Gemini 智慧編譯…")

    candidates = [
        {
            "index": i,
            "source_name": a["source_name"],
            "title": a["title"],
            "is_lung": is_lung(a),
            "summary": a.get("summary", ""),
            "page_excerpt": a.get("page_excerpt", "")[:1200],
            "verified_reference": a.get("verified_reference", ""),
            "has_verified_reference": bool(a.get("verified_reference")),
        }
        for i, a in enumerate(articles)
    ]

    fallback_used = False
    curation_exc = ""

    try:
        # 優先順序：若有設定 ANTHROPIC_API_KEY 則優先使用 Claude Sonnet 5.5；若只有 GEMINI_API_KEY 則使用 Gemini
        if ANTHROPIC_API_KEY:
            print(f"✨ 偵測到 Anthropic API Key，優先使用 Claude Sonnet 5.5 ({CLAUDE_MODEL}) 進行編譯")
            try:
                result = call_claude(candidates, today_str)
            except Exception as claude_err:
                if GEMINI_API_KEY:
                    print(f"[WARN] Claude 編譯失敗（{claude_err}），自動無縫降級切換至 Gemini ({GEMINI_MODEL}) 繼續執行...")
                    result = call_gemini(candidates, today_str, articles)
                else:
                    raise claude_err
        elif GEMINI_API_KEY:
            print(f"✨ 偵測到 Google AI Studio API Key，使用 Gemini ({GEMINI_MODEL}) 進行編譯")
            result = call_gemini(candidates, today_str, articles)
        else:
            raise RuntimeError("未提供任何有效的 API Key (ANTHROPIC_API_KEY 或 GEMINI_API_KEY)")
        picked = pick_valid_posts(result, articles)
        picked = mix_by_cancer(picked, 5, LUNG_TARGET, get_article=lambda x: x[1])
        posts = [assemble_post(raw, art, n) for n, (raw, art) in enumerate(picked, 1)]

        if 0 < len(posts) < 5:
            print(f"ℹ️ 本次成功編譯 {len(posts)} 則新研究，自動由現有庫存補足至 5 則")
            existing_path = os.path.join(base_dir, "data", "daily_posts.json")
            if os.path.exists(existing_path):
                with open(existing_path, "r", encoding="utf-8") as ef:
                    existing_posts = json.load(ef).get("posts", [])
                new_titles = {p.get("original_title") for p in posts}
                for ep in existing_posts:
                    if ep.get("original_title") not in new_titles:
                        n_idx = len(posts) + 1
                        ep["id"] = f"post-{n_idx}"
                        ep["theme_color"], ep["accent_color"] = PALETTES[(n_idx - 1) % len(PALETTES)]
                        posts.append(ep)
                        if len(posts) == 5:
                            break
        if len(posts) < 5:
            raise ValueError(f"有效貼文僅 {len(posts)} 則，未達 5 則標準")
    except Exception as exc:
        fallback_used = True
        curation_exc = str(exc)
        print(f"❌ 本次 Gemini 編譯失敗：{exc}")
        if isinstance(exc, BillingError):
            print("💳 原因：Google AI Studio 專案的預付額度（prepayment credits）已用完。")
            print("   請至 https://ai.studio/projects 儲值或調整計費，之後重新 Run workflow 即可。")
        print("ℹ️ 網站保留原本的日期與內容（不會用舊文章冒充今日更新）。")
        sync_existing(base_dir)
        sys.exit(1)

    write_outputs(base_dir, {
        "date": today_str,
        "generated_at": now.isoformat(),
        "posts": posts,
        "curation_status": "new_curation",
    })
    save_seen_titles(base_dir, seen_titles, posts)
    print(f"✅ 已完成 {today_str} 共 {len(posts)} 則癌症研究編譯！")
