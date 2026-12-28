"""
coach_gui/llm_client.py
標準ライブラリ urllib.request のみで Gemini / OpenAI / Anthropic / OpenRouter / OpenAI互換(Ollama等) へ
接続するハイブリッドAI検討室チャットアダプタ。
APIキーはメモリ上の一時利用のみとし、ログ出力・ファイル保存は一切行わない。
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Protocol

from coach_core import shogi
from coach_core import prompts


MAX_LLM_RESPONSE_BYTES = 4 * 1024 * 1024  # 4MB 上限 (OOM防止)
_DEFAULT_OPENAI_COMPAT_BASE = "http://127.0.0.1:11434/v1"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """SSRF・認証ヘッダ転送防止のため HTTP リダイレクト自動追従を完全禁止するハンドラ"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "セキュリティ上の理由により LLM API からのリダイレクトは無効化されています",
            headers,
            fp,
        )


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower().strip("[]")
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def validate_openai_compat_base_url(raw_url: str) -> shogi.Result[str, str]:
    """openai_compat 用の base_url を検証する（https限定、ループバックのみhttp許可、リンクローカル/file://拒否）"""
    cleaned = raw_url.strip().rstrip("/") or _DEFAULT_OPENAI_COMPAT_BASE
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower()
    if scheme not in ("http", "https") or not host:
        return shogi.Err("openai_compat の Base URL は http:// または https:// 形式で指定してください")
    if scheme == "http" and not _is_loopback_host(host):
        return shogi.Err("セキュリティ上、外部ホストへの通信は https:// のみ許可されています（http:// はローカル 127.0.0.1 / localhost のみ）")
    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
        if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified:
            return shogi.Err("リンクローカル・マルチキャスト等の特殊IPアドレスは指定できません")
    except ValueError:
        if not _is_loopback_host(host):
            try:
                for info in socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM):
                    ip_str = info[4][0]
                    ip_obj = ipaddress.ip_address(ip_str)
                    if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified:
                        return shogi.Err("リンクローカルアドレスへ解決されるホストは指定できません")
            except OSError:
                pass
    return shogi.Ok(cleaned)


def _should_use_env_compat_key(resolved_base: str) -> bool:
    """openai_compat で環境変数 OPENAI_COMPAT_API_KEY の自動付与を許可してよい宛先か判定する"""
    target_host = (urllib.parse.urlsplit(resolved_base).hostname or "").lower()
    if _is_loopback_host(target_host):
        return True
    env_base = os.environ.get("OPENAI_COMPAT_BASE_URL", "").strip()
    if env_base:
        env_host = (urllib.parse.urlsplit(env_base).hostname or "").lower()
        return bool(env_host) and env_host == target_host
    return False


SYSTEM_ROLE_PROMPT = prompts.SYSTEM_ROLE_PROMPT

DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-helium",
    "openai": "gpt-6.2-sol",
    "anthropic": "claude-sonnet-5-6",
    "openrouter": "openrouter/free",
    "openai_compat": "llama3.1",
}

ENV_KEY_MAP: dict[str, str] = {
    "gemini": "GEMINI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "openai_compat": "OPENAI_COMPAT_API_KEY",
}


@dataclass(frozen=True)
class LlmReply:
    """LLM応答テキストと実応答モデル名を保持する不変値オブジェクト"""

    text: str
    model: str = ""


@dataclass(frozen=True)
class ChatMessage:
    """1件のチャット発話"""

    role: str  # "user" | "assistant"
    content: str


@dataclass(frozen=True)
class ChatRequest:
    """LLMチャット呼び出しリクエスト"""

    provider: str  # "gemini" | "openai" | "anthropic" | "openrouter" | "openai_compat"
    model: str
    messages: tuple[ChatMessage, ...]
    context_report: str = ""
    api_key: str = ""
    base_url: str = ""
    temperature: float = 0.3
    timeout_sec: int = 60
    explanation_style: str = "beginner"
    extra_system_instruction: str = ""


class LlmChatProvider(Protocol):
    """LLMチャットプロバイダのポート定義"""

    def send(self, req: ChatRequest) -> shogi.Result[str, str]:
        ...


def _strip_embedded_protocol(report: str) -> str:
    """レポート末尾に埋め込まれた重複 Φ_Lang ヘッダーおよび @Coach_Protocol ブロックを除去する純粋関数"""
    return prompts.strip_protocol_block(report)


def build_system_prompt(
    context_report: str,
    explanation_style: str = "beginner",
    extra_system_instruction: str = "",
) -> str:
    """Φ_Langスイッチ・@Coach_Protocol・最新局面レポート・追加システム指示を結合したシステムプロンプトを構築する純粋関数"""
    _ = explanation_style
    return prompts.build_api_system_prompt(context_report, extra_system_instruction=extra_system_instruction)


def resolve_api_key(provider: str, request_key: str) -> str:
    """リクエスト内キーを優先し、未指定時は環境変数から解決する"""
    if request_key and request_key.strip():
        return request_key.strip()
    env_name = ENV_KEY_MAP.get(provider, "")
    return os.environ.get(env_name, "").strip() if env_name else ""


def build_http_request_spec(req: ChatRequest) -> shogi.Result[tuple[str, dict[str, str], dict[str, object]], str]:
    """プロバイダ別の (url, headers, json_payload) を構築する純粋関数"""
    provider = req.provider.strip().lower()
    if provider not in DEFAULT_MODELS:
        return shogi.Err(f"未対応のLLMプロバイダです: {req.provider}")
    if not req.messages:
        return shogi.Err("送信するメッセージが空です")

    model = req.model.strip() or DEFAULT_MODELS[provider]
    api_key = resolve_api_key(provider, req.api_key)
    system_text = build_system_prompt(req.context_report, req.explanation_style, req.extra_system_instruction)

    if provider == "gemini":
        if not api_key:
            return shogi.Err("Gemini APIキーが未設定です (画面入力または環境変数 GEMINI_API_KEY)")
        safe_model = urllib.parse.quote(model, safe="-._")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{safe_model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        contents = [
            {
                "role": "model" if m.role == "assistant" else "user",
                "parts": [{"text": m.content}],
            }
            for m in req.messages
        ]
        payload: dict[str, object] = {
            "system_instruction": {"parts": [{"text": system_text}]},
            "contents": contents,
            "generationConfig": {"temperature": req.temperature},
        }
        return shogi.Ok((url, headers, payload))

    if provider in ("openai", "openrouter", "openai_compat"):
        if provider == "openai" and not api_key:
            return shogi.Err("OpenAI APIキーが未設定です (画面入力または環境変数 OPENAI_API_KEY)")
        if provider == "openrouter" and not api_key:
            return shogi.Err("OpenRouter APIキーが未設定です (画面入力または環境変数 OPENROUTER_API_KEY)")
        if provider == "openai_compat":
            base_res = validate_openai_compat_base_url(req.base_url)
            if isinstance(base_res, shogi.Err):
                return base_res
            base = base_res.value
            if not (req.api_key and req.api_key.strip()) and not _should_use_env_compat_key(base):
                api_key = ""
        elif provider == "openrouter":
            base = "https://openrouter.ai/api/v1"
        else:
            base = "https://api.openai.com/v1"
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if provider == "openrouter":
            headers["X-Title"] = prompts.APP_ASCII_TITLE
        msgs = [{"role": "system", "content": system_text}] + [
            {"role": "assistant" if m.role == "assistant" else "user", "content": m.content}
            for m in req.messages
        ]
        payload = {
            "model": model,
            "messages": msgs,
            "temperature": req.temperature,
        }
        return shogi.Ok((url, headers, payload))

    if not api_key:
        return shogi.Err("Anthropic APIキーが未設定です (画面入力または環境変数 ANTHROPIC_API_KEY)")
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "Content-Type": "application/json",
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }
    payload = {
        "model": model,
        "max_tokens": 2048,
        "temperature": req.temperature,
        "system": system_text,
        "messages": [
            {"role": "assistant" if m.role == "assistant" else "user", "content": m.content}
            for m in req.messages
        ],
    }
    return shogi.Ok((url, headers, payload))


def extract_reply_with_model(
    provider: str,
    data: dict[str, object],
    fallback_model: str = "",
) -> shogi.Result[LlmReply, str]:
    """プロバイダ別のJSONレスポンスからアシスタント返答テキストと実応答モデル名を抽出する純粋関数"""
    prov = provider.strip().lower()
    fb = fallback_model.strip() or DEFAULT_MODELS.get(prov, "")
    raw_err = data.get("error")
    if isinstance(raw_err, dict):
        err_msg = str(raw_err.get("message") or raw_err.get("code") or raw_err).strip()
        return shogi.Err(f"LLM APIエラー: {err_msg[:300]}")
    if isinstance(raw_err, str) and raw_err.strip():
        return shogi.Err(f"LLM APIエラー: {raw_err.strip()[:300]}")
    try:
        if prov == "gemini":
            raw_m = data.get("modelVersion") or data.get("model") or ""
            actual_model = str(raw_m).strip() if isinstance(raw_m, str) else ""
            cands = data.get("candidates")
            if isinstance(cands, list) and cands:
                content = cands[0].get("content", {})
                parts = content.get("parts", []) if isinstance(content, dict) else []
                texts = [str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("text")]
                if texts:
                    return shogi.Ok(LlmReply(text="\n".join(texts), model=actual_model or fb))
            return shogi.Err("Gemini APIの応答にテキストが含まれていませんでした")

        if prov in ("openai", "openrouter", "openai_compat"):
            raw_m = data.get("model") or ""
            actual_model = str(raw_m).strip() if isinstance(raw_m, str) else ""
            choices = data.get("choices")
            if isinstance(choices, list) and choices:
                msg = choices[0].get("message", {})
                if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                    return shogi.Ok(LlmReply(text=msg["content"], model=actual_model or fb))
            return shogi.Err("OpenAI互換APIの応答にテキストが含まれていませんでした")

        if prov == "anthropic":
            raw_m = data.get("model") or ""
            actual_model = str(raw_m).strip() if isinstance(raw_m, str) else ""
            content = data.get("content")
            if isinstance(content, list) and content:
                texts = [str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text"]
                if texts:
                    return shogi.Ok(LlmReply(text="\n".join(texts), model=actual_model or fb))
            return shogi.Err("Anthropic APIの応答にテキストが含まれていませんでした")
    except Exception as exc:
        return shogi.Err(f"LLM応答の解析に失敗しました: {exc}")

    return shogi.Err(f"未対応のLLMプロバイダです: {provider}")


def extract_reply_text(provider: str, data: dict[str, object]) -> shogi.Result[str, str]:
    """プロバイダ別のJSONレスポンスからアシスタント返答テキストのみを抽出する純粋関数（後方互換）"""
    res = extract_reply_with_model(provider, data)
    if isinstance(res, shogi.Err):
        return res
    return shogi.Ok(res.value.text)


def invoke_llm_with_meta(llm_client: LlmChatProvider, req: ChatRequest) -> shogi.Result[LlmReply, str]:
    """send_with_meta 対応クライアントなら実応答モデル名付きで呼び出し、従来実装にはリクエスト側モデル名を補完する"""
    send_meta = getattr(llm_client, "send_with_meta", None)
    if callable(send_meta):
        return send_meta(req)
    res = llm_client.send(req)
    if isinstance(res, shogi.Err):
        return res
    prov = req.provider.strip().lower()
    fallback_m = req.model.strip() or DEFAULT_MODELS.get(prov, "")
    return shogi.Ok(LlmReply(text=res.value, model=fallback_m))


class UrllibLlmClient:
    """標準ライブラリ urllib.request による LLM クライアント実装"""

    def send_with_meta(self, req: ChatRequest) -> shogi.Result[LlmReply, str]:
        spec_res = build_http_request_spec(req)
        if isinstance(spec_res, shogi.Err):
            return spec_res
        url, headers, payload = spec_res.value
        prov = req.provider.strip().lower()
        req_model = req.model.strip() or DEFAULT_MODELS.get(prov, "")
        secret = resolve_api_key(prov, req.api_key)

        def _redact(text: str) -> str:
            if not secret:
                return text
            out = text.replace(secret, "***")
            quoted = urllib.parse.quote(secret, safe="")
            if quoted and quoted != secret:
                out = out.replace(quoted, "***")
            return out

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        http_req = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
        timeout_sec = max(5, int(req.timeout_sec))
        deadline = time.monotonic() + timeout_sec
        opener = urllib.request.build_opener(_NoRedirectHandler())

        try:
            with opener.open(http_req, timeout=timeout_sec) as resp:
                chunks: list[bytes] = []
                total_bytes = 0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"LLM API応答がタイムアウトしました ({timeout_sec}秒)")
                    raw_fp = getattr(resp, "fp", None)
                    raw_sock = getattr(getattr(raw_fp, "raw", None), "_sock", None)
                    if raw_sock is not None and hasattr(raw_sock, "settimeout"):
                        try:
                            raw_sock.settimeout(remaining)
                        except Exception:
                            pass
                    chunk = resp.read(8192)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > MAX_LLM_RESPONSE_BYTES:
                        raise ValueError(
                            f"LLM API応答サイズが上限 ({MAX_LLM_RESPONSE_BYTES // (1024 * 1024)}MB) を超えました"
                        )
                    chunks.append(chunk)
                raw = b"".join(chunks).decode("utf-8", errors="replace")
        except TimeoutError as exc:
            return shogi.Err(_redact(str(exc) or f"LLM API応答がタイムアウトしました ({timeout_sec}秒)"))
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:400]
            except Exception:
                pass
            return shogi.Err(_redact(f"LLM API HTTPエラー ({exc.code}): {err_body or exc.reason}"))
        except urllib.error.URLError as exc:
            return shogi.Err(_redact(f"LLM APIへの接続に失敗しました: {exc.reason}"))
        except Exception as exc:
            return shogi.Err(_redact(f"LLM API通信エラー: {exc}"))

        try:
            parsed = json.loads(raw)
        except Exception as exc:
            return shogi.Err(f"LLM APIのJSONパースに失敗しました: {exc}")
        if not isinstance(parsed, dict):
            return shogi.Err("LLM APIの応答形式が不正です")
        return extract_reply_with_model(req.provider, parsed, fallback_model=req_model)

    def send(self, req: ChatRequest) -> shogi.Result[str, str]:
        res = self.send_with_meta(req)
        if isinstance(res, shogi.Err):
            return res
        return shogi.Ok(res.value.text)


def parse_chat_messages(raw_messages: object) -> shogi.Result[tuple[ChatMessage, ...], str]:
    """HTTPリクエストの messages 配列を検証・変換する純粋関数"""
    if not isinstance(raw_messages, list) or not raw_messages:
        return shogi.Err("messages は1件以上の配列で指定してください")
    out: list[ChatMessage] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role", "user")).strip().lower()
        if role not in ("user", "assistant"):
            role = "user"
        content = str(item.get("content", "")).strip()
        if content:
            out.append(ChatMessage(role=role, content=content))
    if not out:
        return shogi.Err("有効なメッセージ内容がありません")
    return shogi.Ok(tuple(out))
