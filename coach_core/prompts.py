"""
coach_core/prompts.py
棋響 (Kikyo) の全LLMプロンプト・レポート見出し・定型マーカーの単一情報源 (SSOT)。
Layer 1 (常時必須コア: キャッシュ固定) と Layer 2 (レポート連動・条件付きルール) の2層構造で管理する。
"""

from __future__ import annotations

from typing import Mapping


APP_DISPLAY_NAME = "棋響 (Kikyo)"
APP_ASCII_TITLE = "Kikyo (Shogi Coach)"
REPORT_TITLE_PREFIX = "棋響 (Kikyo)"

REPORT_LEGEND_LINE = (
    "※凡例: 評価値は先手視点(▲+/△-) / 移動方向タグ[上/引/寄/左/右]は指し手本人視点 / 王手の手のみ[王手]付与"
)

MARKER_VALUE_REVERSAL_PREFIX = "※注目: 駒損得と評価値の向きが逆転"
MARKER_VALUE_REVERSAL = f"{MARKER_VALUE_REVERSAL_PREFIX}（犠牲・駒の働き差・先のとがめが主因）"
MARKER_DESPERATE_SPITE_CHECK = (
    "※AI補足: すでに相手勝勢（大差）で、推奨手は自玉の即詰みを先延ばしにするための駒捨て延命王手（実戦的な逆転筋ではない）。"
)
MARKER_DESPERATE_DELAY = (
    "※AI補足: すでに相手勝勢（大差）で、推奨手は即詰みを先延ばしにする延命手（実戦的な逆転筋ではない）。"
)

PHI_COACH_HEADER = (
    "[ phi:v3.8 | role:shogi_causal_translator | fact:strict | lang:ja ]\n"
    "@Pipe Report_1D_Diff -> Verify(▲先手/△後手, [王手]のみ王手, 方向タグ, 通算手数) -> Causal_Story(ja)"
)

# Layer 1: 常時必須コア（9項目 / プロンプトキャッシュ対象）
CORE_STRICT_RULES = """■ 厳守制約
  - [Fact_Only]: レポート記載の評価値・PV・差分・持駒(`Δ持駒`/`途中収支`)・盤面のみを根拠とし、記載外の推測・暗算は禁止。成り前後の駒名（飛/竜・角/馬・歩/と金）や記載外の利き駒名を推測・混同するな。
  - [Check_Truth]: 王手と呼んでよいのは `[王手]` 付きの手のみ（タグなし手を王手・王手飛車・連続王手と呼ぶな）。本文出力では `[王手]` を残さず「▲３四桂打（王手）」等と自然な日本語に直せ。
  - [Direction_Tag]: 駒の移動方向は `[上/引/寄/左/右]`（指し手本人視点: 例 `[右寄]`=右へ横移動、`[引]`=後退）で把握せよ。本文出力では `[上][左寄][引]` 等の角括弧タグを残さず、`▲６五銀(76)` のように移動元座標を添えるか「76の銀を65へ上がる」等と自然な将棋表現に直せ。大駒の利きや盤上位置は上下左右を使わず「8筋の縦利き」「4段目の横利き」「57馬から79への斜め利き」等と筋・段・座標で述べよ。段数は盤面表記の数字をそのまま呼び暗算変換するな。
  - [Score_Axis]: 評価値(▲+ / △-)・退路・持駒・利き数はすべて `▲先手/△後手` の絶対主語。数値差と1D構造差分を因果で結べ。
  - [King_Safety_Context]: 相手接触0で端・下段へ寄る動き（入城）は「安全化」、接触増で狭まる時のみ「追い詰められた」と語れ。`退路○マス・広がり○・接触○` の生数値は安全度を読み取る裏の計器とし、本文での数値羅列を避け（王手・詰み・危機の終盤を除く）、「周囲の金銀で堅い」「戦場から遠く安全」「上へ広く抜け出せる」など自然な将棋の言葉へ昇華せよ。中盤は玉のマス目より攻防の主役駒（大駒・金銀・持駒）の働きと位置関係を軸に語れ。"""

CORE_STYLE_RULES = """■ 解説スタイル
  - [Natural_Japanese]: まず「なぜ良い/悪いか」の結論を平易な日本語で示し、内部記号（`─味方支え→`,`─敵狙い→`,`￤ 影:`,`~天秤変化`,`Δ`,`空`）をそのまま出さず、「玉の懐の広さ」「香車が歩の奥の金まで睨む」「4段目の横利きが通った」等と噛み砕け。
  - [Eval_Nuance]: cp差より `Δ勝率` を最重視せよ。`10%以上`（非決着帯の詰み絡み含む）=明確な分水嶺、`5〜10%`=有力なポイント、`5%未満`（互角帯200cp未満や既勝勢帯の差）=互角・方針差/精度差とし悪手扱いするな。
  - [Intent_Reading]: `[Fact_Only]` を土台に対局者の構想や読みのすれ違いを断定せず（「〜という構想の可能性があります」等）読み解いてよい。大差終盤で勝ち筋の骨格が共通なら実戦的妥当性も添えよ。
  - [Cross_Domain_Analogy]: 自然な例えが浮かぶ核心場面のみ回答全体で最大1箇所、「掃除・片づけ」等の平凡な比喩を避け、構造が一致する短い異分野メタファー（料理の下ごしらえ・建築の足場等）を1文だけ添えよ（毎ターン強制・誇張禁止）。"""

CORE_PROTOCOL_BLOCK = f"@Coach_Protocol (解説ルール: 厳守)\n{CORE_STRICT_RULES}\n\n{CORE_STYLE_RULES}"

# API直結専用: What-If 案内は Web版コピペ/CLI へは出さず、API直結の初回解説のみ許可
API_INTERACTIVE_HOOK_LINE = (
    "  - [Interactive_Hook]: 初回の全体解説のみ最重要分岐1箇所の末尾へ"
    "「盤面で実際に動かして What-If で確かめてみてください」と1行添えてよい（2ターン目以降の追加質問時は不要）。"
)

# Layer 2: レポート本文の出現要素に応じた条件付きルール定義
_RULE_STEP_ATTRIBUTION = (
    "  - [Step_Attribution]: `[直接比較]` や退路・ピン・1手パスの通算手数"
    "（本譜:`81手目`、変化/推奨:`仮想81手目`）をそのまま引用し、相対手数や途中手・最終手の混同を避けよ。"
)
_RULE_KING_REVIVAL = (
    "  - [King_Revival]: `実効N:玉1`（清算後の玉復活）と `+絶対ピン発生` / `▲28香ピン`"
    "（動けず利き0）を明確に区別せよ。"
)
_RULE_THREAT_BASE = (
    "  - [Threat_Truth]: `[1手パス検証]` の `【詰めろ】`・`【放置厳禁】`・`【継続の狙い】`・`【緩やかな狙い】`（放置可寄り）は放置時の本命脅威。"
    "単純な速度比較と決めつけず評価値・PVと合わせ「受け必須／攻防一体／放置可」を読み解け。"
)
_RULE_THREAT_OTHER_SECTOR = (
    "`別方面` は直前手の狙いでなく別戦場の既存急所のため直前手とこじつけるな。"
)
_RULE_THREAT_ZUGZWANG = (
    "`【手待ち・間合い局面(手番渡し歓迎)】` は相手がパスしても得しない駒組飽和のため、"
    "待機手・2手移動を無駄手扱いせず間合いの駆け引きとして語れ。"
)
_RULE_DESPERATE_CHECK = (
    "  - [Desperate_Check_Context]: `⏳敗勢時の延命` / `延命王手` は大勢決着後の手数稼ぎ。"
    "「粘れば逆転」と過剰評価せず本譜の投了図づくりと対比して冷静に語れ。"
)
_RULE_STORY_FLOW_BASE = (
    "  - [Story_Flow]: 冒頭で本局最大の分水嶺を結論づけ、各分岐を単発にせず"
    "前の分岐の駒・利きが次にどう働いたか1局の物語として繋げよ。"
)
_RULE_STORY_FLOW_REFUTE = (
    "`※相手最善のとがめ` がある分岐は相手が逃した真のとがめ筋にも触れてよい。"
)
_RULE_RESONANCE = (
    "  - [Resonance_Hint]: `PV急所手筋(Floodgate共鳴)` は参考ヒント（先頭手数は基準局面からの相対手数）。"
    "「Floodgate」「共鳴0.xx」等の内部語・生数値は本文へ出さず自然な将棋表現へ言い換え、`⚠️捨駒/危険` は鋭い捨駒手筋候補として評価値と合わせて読み解け。"
)


def _select_contextual_rules(report_body: str | None) -> tuple[list[str], list[str]]:
    """レポート本文に出現するタグに応じて必要な条件付きルール (厳守制約側, スタイル側) を選択する純粋関数"""
    include_all = report_body is None
    text = report_body or ""

    strict_extra: list[str] = []
    style_extra: list[str] = []

    if include_all or any(k in text for k in ("[直接比較", "仮想", "開通:", "閉鎖:")):
        strict_extra.append(_RULE_STEP_ATTRIBUTION)

    if include_all or ("実効" in text) or ("ピン" in text):
        strict_extra.append(_RULE_KING_REVIVAL)

    if include_all or ("[1手パス検証" in text):
        threat_parts = [_RULE_THREAT_BASE]
        if include_all or ("別方面" in text):
            threat_parts.append(_RULE_THREAT_OTHER_SECTOR)
        if include_all or ("手待ち・間合い局面" in text):
            threat_parts.append(_RULE_THREAT_ZUGZWANG)
        strict_extra.append("".join(threat_parts))

    if include_all or ("⏳敗勢時の延命" in text):
        style_extra.append(_RULE_DESPERATE_CHECK)

    if include_all or ("## 分岐 " in text):
        story_parts = [_RULE_STORY_FLOW_BASE]
        if include_all or ("※相手最善のとがめ" in text):
            story_parts.append(_RULE_STORY_FLOW_REFUTE)
        style_extra.append("".join(story_parts))

    if include_all or ("Floodgate共鳴" in text):
        style_extra.append(_RULE_RESONANCE)

    return strict_extra, style_extra


def build_protocol_body(report_body: str | None = None) -> str:
    """Layer 1 と該当 Layer 2 を統合した @Coach_Protocol 文字列を返す純粋関数（None時はフル構成）"""
    strict_extra, style_extra = _select_contextual_rules(report_body)
    strict_lines = [CORE_STRICT_RULES] + strict_extra
    style_lines = [CORE_STYLE_RULES] + style_extra
    return "@Coach_Protocol (解説ルール: 厳守)\n" + "\n".join(strict_lines) + "\n\n" + "\n".join(style_lines)


def build_contextual_protocol(report_body: str) -> str:
    """API直結向け: レポート本文に出現した要素の条件付きルール (Layer 2) のみを返す純粋関数"""
    strict_extra, style_extra = _select_contextual_rules(report_body)
    extra = strict_extra + style_extra
    if not extra:
        return ""
    return "@Contextual_Protocol (本レポート固有の追加ルール)\n" + "\n".join(extra)


# 後方互換フル構成定数（全14共通ルール）
COACH_PROTOCOL_BLOCK = build_protocol_body(None)

# API直結用の固定システムプロンプト（Layer 1 固定 + API限定 Interactive_Hook でキャッシュ最適化）
SYSTEM_ROLE_PROMPT = (
    PHI_COACH_HEADER
    + f"\n\nあなたは対話型・将棋検討室『{APP_DISPLAY_NAME}』の『最強の聞き手AI』です。"
    "ユーザーと盤面を挟み、耳元のインカム（USI評価値・PV・1Dトポロジー差分）を因果関係でわかりやすく通訳してください。\n"
    "以下のルールを厳守し、日本語で簡潔かつ実践的に回答してください。\n\n"
    + CORE_PROTOCOL_BLOCK
    + "\n"
    + API_INTERACTIVE_HOOK_LINE
)

COLUMN_FIREWALL_BLOCK = (
    "[Column_Firewall (Web検索コラム隔離ルール)]\n"
    "- Web検索可能な場合のみ、本編（[Fact_Only]厳守）完了後に区切り線（---）を挟み『【補足コラム】』を設けよ。\n"
    "- 厳格分離: コラム内で本編の座標・1D数値を引用比較するな。本編へWeb検索結果を逆輸入するのも厳禁。\n"
    "- 切り口（1〜2点）: ①戦型・定跡の最新トレンド ②対局者の心理・感想戦・時間配分 ③歴史的・シリーズ文脈"
    "（※②③は参考対局情報の「両対局者・対局日（年月日）」が一致する信頼できる棋譜中継・記事が検索で確認できた場合のみ記載し、それ以外は①のみ）。"
)


def format_protocol_block(report_body: str | None = None) -> str:
    """Φ_Lang 解析スイッチと @Coach_Protocol（report_body指定時は動的選択版）を結合する純粋関数"""
    return f"{PHI_COACH_HEADER}\n{build_protocol_body(report_body)}"


def strip_protocol_block(report: str) -> str:
    """レポート末尾に埋め込まれた Φ_Lang ヘッダーおよび @Coach_Protocol ブロックを除去する純粋関数"""
    cut_positions = [pos for marker in ("[ phi:", "@Coach_Protocol") if (pos := report.find(marker)) >= 0]
    if not cut_positions:
        return report.strip()
    return report[: min(cut_positions)].rstrip()


def build_api_system_prompt(
    context_report: str,
    extra_system_instruction: str = "",
) -> str:
    """
    API直結チャット用のシステムプロンプトを構築する純粋関数。
    先頭に固定 Layer 1 (SYSTEM_ROLE_PROMPT) を配置してプレフィックスキャッシュを最大化し、
    直後に該当レポート固有の Layer 2 (@Contextual_Protocol) とレポート本文を結合する。
    """
    parts = [SYSTEM_ROLE_PROMPT]
    if context_report and context_report.strip():
        cleaned_report = strip_protocol_block(context_report)
        if cleaned_report:
            contextual = build_contextual_protocol(cleaned_report)
            if contextual:
                parts.append(contextual)
            parts.append("=== 現在の検討局面・構造解析レポート ===\n" + cleaned_report)
    if extra_system_instruction and extra_system_instruction.strip():
        parts.append(extra_system_instruction.strip())
    return "\n\n".join(parts)


def build_agent_system_extension(max_steps: int = 3) -> str:
    """自律検証モードON時にシステムプロンプト末尾へ結合するツール使用プロトコル"""
    steps = max(1, min(3, int(max_steps)))
    return (
        "@Autonomous_Engine_Query (自律検証モード: ローカルUSIエンジン利用ルール)\n"
        "  - 既存レポートだけで質問・原因が明快な場合はツールを呼ばず、そのまま最終解説を日本語で出力せよ。\n"
        f"  - 特に Δ勝率が最大の分水嶺、またはユーザーから具体的な本譜手順・意図を問われた場面において、以下の5条件のいずれかに該当しレポートのみでは因果を断定できない場合は、"
        f"推測でこじつけず該当手数の `ply` を指定して検証クエリを1行のみ出力せよ（最大 {steps} 回まで）。\n"
        f"    1. 「{MARKER_VALUE_REVERSAL_PREFIX}」（犠牲・タダ捨て成立）が出ており、駒損を補う具体理由が未判明のとき\n"
        "    2. 「※1手間挟み合流」がある分岐で、合流後に本譜と同じ応手を指すと何が違うか確かめたいとき\n"
        "    3. 推奨PVに銀捨て・叩きの歩など一見損な準備手があり「その準備手を省いて本命を直指しした場合の破綻」または「推奨手順の途中で本譜の攻めを指した場合の差」を確かめたいとき\n"
        "    4. PV内で一見タダで取れそうな駒を相手が取らずに逃げている理由（例：桂捨て王手を同歩と取るとどうなるか）を確かめたいとき\n"
        "    5. ユーザーから本譜手順の意図や別変化の比較（「なぜ1手でなく2手かけるのか？」「代わりに▲◯◯なら？」等）を問われ、既存レポートに該当手数の比較データがないとき（@Mainline_Context の該当 `ply` を指定し、`what_if` で代替手 `ask` と本譜手 `vs` を直接比較せよ）\n"
        "  - 出力フォーマット（いずれか1行のみ）:\n"
        '    * 変化比較: [ENGINE_QUERY: what_if | ply="56" | ask="手1 手2" | vs="比較手(省略時は最善手)" | why="確かめたい疑問を簡潔に"]\n'
        '    * 先の局面解析: [ENGINE_QUERY: analyze | ply="56" | moves="手1 手2" | why="進んだ局面の最善応手を確認"]\n'
        '    * 本譜N手目終了局面そのものの解析: [ENGINE_QUERY: analyze | ply="116" | moves="" | why="本譜116手目終了局面の最善追撃を確認"]\n'
        "  - 単一局面解析のときは `ply` 省略可（現在局面基準）。本譜の任意手数終了局面そのものを解析するときは `moves=\"\"`、仮想変化の先を解析するときは分岐元 `ply` と仮想手順 `moves` を指定せよ。\n"
        "  - 手順は必ず対象局面から指せる合法手順で指定せよ。本譜の手を推奨手順へ接ぎ木する際は、対象駒が存在し戦術的に意味が通る手に絞れ（空マスへの無関係な叩き等は不要）。\n"
        "  - 検証結果を受け取り十分な材料が揃ったら、`[ENGINE_QUERY]` は書かずに通常の最終解説文を出力せよ。反事実検証の結果は最有力筋1本に絞って結論を簡潔に述べよ。"
    )


def _sanitize_meta_value(val: object, max_len: int = 64) -> str:
    """外部KIFメタデータから制御文字・改行を除去し長さを制限する純粋関数"""
    raw = str(val or "")
    cleaned = "".join(" " if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in raw).strip()
    return cleaned[:max_len]


def format_column_firewall_block(metadata: Mapping[str, str] | None = None) -> str:
    """Web検索コラム隔離ブロックを対局メタデータ付きで整形する純粋関数"""
    meta = metadata or {}
    raw_date = _sanitize_meta_value(meta.get("開始日時", ""), max_len=32)
    date_part = raw_date.split()[0] if raw_date else ""
    kisen = _sanitize_meta_value(meta.get("棋戦", ""))
    sente = _sanitize_meta_value(meta.get("先手", ""))
    gote = _sanitize_meta_value(meta.get("後手", ""))
    meta_parts = [
        f"棋戦:{kisen}" if kisen else "",
        f"▲{sente}" if sente else "",
        f"△{gote}" if gote else "",
        f"対局日:{date_part}" if date_part else "",
    ]
    filtered = [p for p in meta_parts if p]
    if filtered:
        return f"{COLUMN_FIREWALL_BLOCK}\n参考対局情報: {' / '.join(filtered)}"
    return COLUMN_FIREWALL_BLOCK


def format_web_copy_prompt(
    report: str,
    include_column_firewall: bool = False,
    metadata: Mapping[str, str] | None = None,
) -> str:
    """Web版AI貼り付け用（動的選択プロトコル先頭配置＋任意Web検索コラム隔離＋レポート本文）を組み立てる純粋関数"""
    report_body = strip_protocol_block(report)
    sections = [
        format_protocol_block(report_body),
        "上記プロトコルを厳守し、末尾の将棋検討レポートを解説してください。",
    ]
    if include_column_firewall:
        sections.append(format_column_firewall_block(metadata))
    sections.append(f"【将棋検討レポート】\n{report_body}")
    return "\n\n".join(sections)
