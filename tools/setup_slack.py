"""Slack の管理チャンネルからの設定(`/agy-setup`)。

受け付けるのは owner だけ、場所は管理チャンネルだけ(owner が未設定の間は `claim <コード>` だけ)。
画面はモーダルで、送信のたびに次の画面へ進み、最後の送信で処理を始める(Slack には 3 秒以内に応える
ので、処理は別のスレッド)。結果は管理チャンネルに記録し、動きが変わる変更は、対象のチャンネルにも
一言知らせる。処理の本体は setup_core(端末の setup と同じもの)。AI は呼ばない(新規プロジェクトの
登録の 1 回を除く)。秘密の値は、ここでは受け取らない。
"""
import itertools
import json
import logging
import os
import re
import threading
from pathlib import Path

import access
import agy_models
import claim
import cred_profiles
import google_sa_mcp_setup
import report
import safe_files
import setup_core as core
import tool_catalog

log = logging.getLogger("agy-slack-bridge")

PREFIX = "setup_"
MODEL_ACTION = "setup_model"    # モデルの選び直し(画面の中の操作)
LOADING = "models_loading"
BACK_ACTION = "setup_back"      # 「戻る」ボタン
NAV_BLOCK = "setup_nav"
ADMIN_REPLACE_ACTION = "setup_admin_replace"
ADMIN_REPLACE_CANCEL_ACTION = "setup_admin_replace_cancel"
MAX_DIALOGS = 50                # 履歴を覚えておく画面の数
NONE = "-"                      # 「使わない」「指定しない」の選択肢
MAX_OPTIONS = 100
MODELS_TTL_SEC = 3600

MENU = (("status", "状態を見る"), ("new", "新しいプロジェクトを作る（チャンネルも作る）"),
        ("map", "既存のプロジェクトを、チャンネルに対応づける"), ("pick", "対応づけたチャンネルの設定を変える"),
        ("root", "新しいプロジェクトの親ディレクトリを変える"))
CHANNEL_MENU = (("look", "見た目とモデル"), ("drive", "Google Drive・ドキュメント等（google-sa-mcp）"),
                ("google", "Google カレンダー・メール"), ("write", "Google カレンダー・メールの書き込みの許可"),
                ("cred", "認証情報のプロファイル"), ("env", "プロジェクトの .env（参照などの追記）"),
                ("mode", "権限の確認（ask / relaxed）"), ("autocommit", "設定ファイルの自動コミット"),
                ("tools", "ツールの導入と利用"),
                ("refresh", "ルールやフックを置き直す"), ("unmap", "対応づけを外す"))


class SlackConfirm(core.Confirm):
    """処理の途中の確認は、Slack では聞かない。置き換えなどはせず、そのことを記録する。"""

    commit_button = True

    def yes_no(self, label: str, default: bool = True) -> bool:
        report.report(f"  [見送り] 確認が要るため、行いません: {label}")
        return False


# --- Block Kit -------------------------------------------------------------------------

def _plain(text: str, limit: int = 75) -> dict:
    return {"type": "plain_text", "text": text[:limit] or "-"}


def _option(value: str, label: str) -> dict:
    return {"text": _plain(label), "value": value}


def _select(block: str, label: str, options: "list[tuple[str, str]]", current: "str | None" = None) -> dict:
    items = [_option(v, t) for v, t in options[:MAX_OPTIONS]]
    element = {"type": "static_select", "action_id": "v", "options": items}
    chosen = next((o for o in items if o["value"] == current), None)
    if chosen:
        element["initial_option"] = chosen
    return {"type": "input", "block_id": block, "label": _plain(label, 2000), "element": element}


def _text(block: str, label: str, current: "str | None" = None, optional: bool = False, hint: str = "") -> dict:
    element = {"type": "plain_text_input", "action_id": "v"}
    if current:
        element["initial_value"] = current
    out = {"type": "input", "block_id": block, "label": _plain(label, 2000), "element": element, "optional": optional}
    if hint:
        out["hint"] = _plain(hint, 2000)
    return out


def _section(text: str) -> "list[dict]":
    """Slack の section は 3000 字まで。分けるときは、行の途中を避ける(書式が壊れる)。"""
    parts, rest = [], text
    while len(rest) > 2900:
        cut = rest.rfind("\n", 0, 2900)
        cut = cut if cut > 0 else 2900
        parts.append(rest[:cut])
        rest = rest[cut:].lstrip("\n")
    parts.append(rest)
    return [{"type": "section", "text": {"type": "mrkdwn", "text": part}} for part in parts]


def _sandbox_lines(sandbox: dict) -> "list[str]":
    """sandbox の設定を、キーごとの行にする。パスは `で囲む(`~` が 2 つあると、打ち消し線の記法になる)。"""
    lines = ["・sandbox（変更は端末で）:"]
    for key, value in sandbox.items():
        items = value if isinstance(value, list) else [value]
        lines.append(f"　　{key}: " + ", ".join("`" + str(v).replace("`", "'") + "`" for v in items))
    return lines


def _view(name: str, title: str, blocks: list, state: dict, submit: "str | None" = "次へ") -> dict:
    view = {"type": "modal", "callback_id": PREFIX + name, "title": _plain(title, 24), "close": _plain("閉じる"),
            "blocks": blocks, "private_metadata": json.dumps(state, ensure_ascii=False)}
    if submit:
        view["submit"] = _plain(submit, 24)
    return view


def _values(view: dict) -> dict:
    """block_id -> 入力された値(選択なら value。未入力は空文字)。"""
    out = {}
    for block, actions in ((view.get("state") or {}).get("values") or {}).items():
        block = _base(block)
        v = next(iter(actions.values()), None) or {}
        if v.get("type") == "static_select" or "selected_option" in v:
            out[block] = (v.get("selected_option") or {}).get("value", "")
        elif v.get("type") == "conversations_select" or "selected_conversation" in v:
            out[block] = v.get("selected_conversation") or ""
        else:
            out[block] = (v.get("value") or "").strip()
    return out


def _loading(view: dict) -> bool:
    return any(b.get("block_id") == LOADING for b in view.get("blocks") or [])


# --- 戻る ------------------------------------------------------------------------------
# Slack の画面の積み重ね(戻る矢印)は 3 枚までなので、画面は差し替え、履歴はブリッジが覚えておく。

def _base(block_id: "str | None") -> str:
    """戻った画面の block_id に付ける番号(`op~3`)を除いたもの。"""
    return re.sub(r"~\d+$", "", block_id or "")


def _renumbered(view: dict, number: "str | None") -> dict:
    """Slack は同じ block_id の欄の入力を引き継ぐので、戻った画面の欄には、新しい block_id を付ける。"""
    if not number:
        return view
    blocks = [{**b, "block_id": f"{_base(b['block_id'])[:240]}~{number}"}
              if b.get("block_id") and b["block_id"] != LOADING else b for b in view["blocks"]]
    return {**view, "blocks": blocks}


def _filled(view: dict, values: dict) -> dict:
    """入力欄の初期値を `values` にした画面。"""
    blocks = []
    for block in view["blocks"]:
        key = _base(block.get("block_id"))
        if block.get("type") == "input" and key in values:
            element, value = dict(block["element"]), values[key]
            if element["type"] == "static_select":
                field, initial = "initial_option", next((o for o in element["options"] if o["value"] == value), None)
            elif element["type"] == "conversations_select":
                field, initial = "initial_conversation", value
            else:
                field, initial = "initial_value", value
            element.pop(field, None)
            if initial:
                element[field] = initial
            block = {**block, "element": element}
        blocks.append(block)
    return {**view, "blocks": blocks}


def _without_back(view: dict) -> dict:
    keys = ("type", "callback_id", "title", "close", "submit", "private_metadata")
    return {**{k: view[k] for k in keys if view.get(k)},
            "blocks": [b for b in view.get("blocks") or [] if _base(b.get("block_id")) != NAV_BLOCK]}


def _with_back(view: dict) -> dict:
    """最初のメニュー以外の画面には、「戻る」ボタンを、画面の先頭(左上)に付ける。"""
    if view.get("callback_id") == PREFIX + "menu":
        return view
    button = {"type": "button", "action_id": BACK_ACTION, "text": _plain("← 戻る")}
    return {**view, "blocks": [{"type": "actions", "block_id": NAV_BLOCK, "elements": [button]}, *view["blocks"]]}


# --- 次の動き ----------------------------------------------------------------------------

def errors(**blocks) -> tuple:
    return {"response_action": "errors", "errors": blocks}, None


def show(view: dict) -> tuple:
    return {"response_action": "update", "view": view}, None


def start(job) -> tuple:
    return {"response_action": "clear"}, job


CLOSE = ({"response_action": "clear"}, None)


class SetupCommands:
    """`host` はブリッジ: owner / admin_channel / channel_map / self_user_id / allowed_bots /
    allowed() / reload_config() を持つ。"""

    def __init__(self, host, client, prefix: Path, config_dir: Path, agy_bin: str = "agy"):
        self.host, self.client = host, client
        self.prefix, self.config_dir, self.agy_bin = prefix, config_dir, agy_bin
        self.config_path = config_dir / "config.yaml"
        self._busy = threading.Lock()           # 設定の処理は、1 つずつ
        self._names: dict = {}                  # channel -> #name(画面は 3 秒以内に出す)
        self._history: dict = {}                # 画面の id -> 前の画面と入力(「戻る」用)
        self._current: dict = {}                # 画面の id -> いま出している画面
        self._numbers = itertools.count(1)

    def prefetch_models(self) -> None:
        """モデルの一覧を、最初の画面に間に合うように取っておく(裏で)。"""
        threading.Thread(target=agy_models.get_models, args=(self.config_dir, self.agy_bin, MODELS_TTL_SEC),
                         daemon=True).start()

    @property
    def command_name(self) -> str:
        return self.host.setup_command

    # --- コマンド ---
    def handle_command(self, payload: dict, respond):
        """`/agy-setup ...`。開く画面は自分で開き、返す言葉は respond(本人にだけ見える)に渡す。
        後で走らせる処理があれば返す。"""
        self.host.reload_config()
        user, channel = payload.get("user_id"), payload.get("channel_id")
        words = (payload.get("text") or "").split()
        sub = words[0].lower() if words else ""
        if sub == "claim":
            return self._claim(user, channel, words[1:], respond)
        if not self.host.owner or user != self.host.owner:
            log.warning("ignoring %s from %r", self.command_name, user)
            return None
        if not self.host.admin_channel:
            return self._set_admin_channel(user, channel, respond)
        if channel != self.host.admin_channel:
            if self._admin_gone():
                return self._offer_new_admin(user, channel, respond)
            respond(f"管理チャンネル <#{self.host.admin_channel}> で実行してください。")
            return None
        if not self.host.allowed(channel, user, "a setup command"):
            respond("このチャンネルは使えません（owner とボットだけの非公開チャンネルにしてください）。")
            return None
        self.prefetch_models()
        state = {"admin": channel}
        views = {"": self._menu_view, "new": self._new_view, "status": self._status_view}
        if sub not in views:
            respond(f"使い方: `{self.command_name}`（メニュー）、`{self.command_name} new`、`{self.command_name} status`")
            return None
        view = _with_back(views[sub](state))
        opened = self.client.views_open(trigger_id=payload.get("trigger_id"), view=view)
        view_id = ((opened or {}).get("view") or {}).get("id")
        self._now_showing(view_id, view)
        if _loading(view):
            return lambda: self._fill_models(view_id, view)
        return None

    def _private_problem(self, user: str, channel: str) -> "str | None":
        return access.refusal(self.client, channel, None, owner=user, self_id=self.host.self_user_id,
                              allowed_bots=self.host.allowed_bots, require_actor=False)

    def _claim(self, user: str, channel: str, words: list, respond):
        if self.host.owner:
            if user == self.host.owner:
                respond("owner は、すでに設定されています。")
            return None
        problem = self._private_problem(user, channel)
        if problem:
            log.warning("claim refused in %s: %s", channel, problem)
            respond("このチャンネルでは登録できません。自分とボットだけの非公開チャンネルで実行してください"
                    "（ボットが参加していないと確認できません）。")
            return None
        problem = claim.verify(self.config_dir, " ".join(words)) if words else "コードを指定してください"
        if problem:
            log.warning("claim by %s refused: %s", user, problem)
            respond(f"登録できません: {problem}")
            return None
        respond("登録します。結果はこのチャンネルに投稿します。")
        return self._job("owner と管理チャンネルの登録", lambda: core.claim(self.config_path, user, channel, self.prefix),
                         record=channel)

    def _admin_gone(self) -> bool:
        """管理チャンネルが、削除された(または、ボットが見られない)かアーカイブされている。確かめられないとき(通信の
        失敗など)は、無くなったとは言わない。"""
        try:
            return bool(self.client.conversations_info(channel=self.host.admin_channel)["channel"].get("is_archived"))
        except Exception as exc:
            response = getattr(exc, "response", None)
            try:
                return response is not None and response.get("error") == "channel_not_found"
            except Exception:
                return False

    def _new_admin_problem(self, user: str, channel: str) -> "str | None":
        if channel in self.host.channel_map:
            return "プロジェクトに対応づけたチャンネルは、管理チャンネルにできません。別の非公開チャンネルで実行してください。"
        if self._private_problem(user, channel):
            return "管理チャンネルにできるのは、自分とボットだけの非公開チャンネルです。"
        return None

    def _offer_new_admin(self, user: str, channel: str, respond):
        """管理チャンネルが無くなっている。実行したチャンネルを新しい管理チャンネルにするか、owner に聞く。"""
        problem = self._new_admin_problem(user, channel)
        if problem:
            respond(f"管理チャンネルが見つかりません。{problem}")
            return None
        text = "管理チャンネルが見つかりません（削除またはアーカイブされています）。このチャンネルを新しい管理チャンネルにしますか?"
        button = {"type": "button", "action_id": ADMIN_REPLACE_ACTION, "style": "primary",
                  "text": _plain("管理チャンネルにする"), "value": json.dumps({"channel": channel})}
        cancel = {"type": "button", "action_id": ADMIN_REPLACE_CANCEL_ACTION,
                  "text": _plain("やめる"), "value": json.dumps({"channel": channel})}
        self._post(channel, text, _section(text) + [{"type": "actions", "elements": [button, cancel]}])
        respond("管理チャンネルが見つかりません。このチャンネルに、確認のボタンを出しました。")
        return None

    def handle_admin_replace(self, body: dict):
        """「管理チャンネルにする」ボタン。押した時点で、すべての条件を確かめ直す。"""
        self.host.reload_config()
        channel, user = (body.get("channel") or {}).get("id"), (body.get("user") or {}).get("id")
        if not self.host.owner or user != self.host.owner or not self.host.admin_channel \
                or channel == self.host.admin_channel or not self._admin_gone():
            return None
        ts = (body.get("message") or {}).get("ts")
        problem = self._new_admin_problem(user, channel)
        if ts:
            self.client.chat_update(channel=channel, ts=ts, blocks=[],
                                    text=problem or "このチャンネルを管理チャンネルにします。")
        if problem:
            return None
        return self._job("管理チャンネルの登録", lambda: core.claim(self.config_path, None, channel, self.prefix),
                         record=channel)

    def handle_admin_replace_cancel(self, body: dict):
        """「やめる」ボタン。質問を閉じる(管理チャンネルは変えない)。"""
        self.host.reload_config()
        channel, user = (body.get("channel") or {}).get("id"), (body.get("user") or {}).get("id")
        ts = (body.get("message") or {}).get("ts")
        if not self.host.owner or user != self.host.owner or not channel or not ts:
            return None
        self.client.chat_update(channel=channel, ts=ts, blocks=[], text="管理チャンネルは変えませんでした。")
        return None

    def _set_admin_channel(self, user: str, channel: str, respond):
        """owner はいるが管理チャンネルが無い(以前の版からの更新)。実行した非公開チャンネルにする。"""
        if channel in self.host.channel_map:
            respond("プロジェクトに対応づけたチャンネルは、管理チャンネルにできません。別の非公開チャンネルで実行してください。")
            return None
        if self._private_problem(user, channel):
            respond("管理チャンネルにできるのは、自分とボットだけの非公開チャンネルです。")
            return None
        respond("このチャンネルを管理チャンネルにします。")
        return self._job("管理チャンネルの登録", lambda: core.claim(self.config_path, None, channel, self.prefix),
                         record=channel)

    # --- 処理の実行と記録 ---
    def _post(self, channel: str, text: str, blocks: "list[dict] | None" = None) -> None:
        try:
            self.client.chat_postMessage(channel=channel, text=text, blocks=blocks)
        except Exception:
            log.exception("failed to post to %s", channel)

    def _job(self, title: str, work, record: "str | None" = None, notify: "dict | None" = None, folder=None):
        """後で走らせる処理。`work()` の中の report() を集めて、管理チャンネルに記録する。
        `notify`: 成功したら知らせる {channel: 文}。`folder`: 終わった後、未コミットがあればボタンを出す。"""
        def run():
            where = record or self.host.admin_channel
            with self._busy, report.capture() as lines:
                failed = None
                result = {}
                offers: dict = {}               # 「コミットする」を出す folder -> パス(None は全部)
                with safe_files.journal() as changes:
                    try:
                        result = work() or {}
                    except core.SetupError as exc:
                        failed = str(exc)
                    except Exception:
                        log.exception("setup from Slack failed: %s", title)
                        failed = "想定外のエラーです。ブリッジのログを確認してください。"
                self.host.reload_config()
                target = result.get("folder", folder) if isinstance(result, dict) else folder
                if not failed:
                    try:
                        offers = self._commits(target, changes)
                    except Exception:
                        log.exception("committing after a setup job failed: %s", title)
                        report.report("  [警告] コミットの処理に失敗しました。ブリッジのログを確認してください")
            body = "\n".join(l for l in lines if l.strip())
            body = cred_profiles.mask(body, cred_profiles.all_secrets(str(self.config_dir)))
            head = f":x: {title}: {failed}" if failed else f":gear: {title}"
            self._post(where, head)
            if body:
                for i in range(0, len(body), 2800):
                    self._post(where, "```" + body[i:i + 2800].replace("```", "ˋˋˋ") + "```")
            if failed:
                return
            for channel, text in {**(notify or {}), **(result.get("notify", {}) if isinstance(result, dict) else {})}.items():
                if channel != where:
                    self._post(channel, f":gear: 設定が変わりました: {text}")
            for where_folder, paths in offers.items():
                self._offer_commit(where, where_folder, paths)
        return run

    def _auto_commit_folders(self) -> "set[Path]":
        """設定のファイルを自動でコミットするプロジェクトのディレクトリ。"""
        wanted = {e.get("project") for e in self.host.channel_map.values() if e.get("auto_commit") is True}
        return {Path(os.path.realpath(p["folder"])) for p in core.list_agy_projects() if p["id"] in wanted and p["folder"]}

    def _commits(self, target: "Path | None", changes: dict) -> dict:
        """処理の後のコミット。自動のプロジェクトは、ブリッジの変更だけをコミットし、できなかった分だけ
        ボタンを出す。それ以外は、未コミットがあればボタンを出す。"""
        offers: dict = {}
        automatic = self._auto_commit_folders()
        core.use_install(self.prefix, self.config_dir)
        for folder, changed in changes.items():
            if Path(os.path.realpath(folder)) in automatic:
                left = core.commit_own(folder, changed)
                if left:
                    offers[folder] = left
        for folder in [*([target] if target else []), *changes]:
            if Path(os.path.realpath(folder)) not in automatic and core.uncommitted(folder):
                if all(os.path.realpath(folder) != os.path.realpath(o) for o in offers):
                    offers[folder] = None
        return offers

    def _offer_commit(self, channel: str, folder: Path, only: "list[str] | None" = None) -> None:
        paths = only or core.uncommitted(folder)
        status = core.project_git(folder, "status", "--porcelain", "--", *paths).stdout.rstrip()
        why = "自動ではコミットできなかった設定のファイルがあります（ほかの変更と切り分けられません）" if only \
            else "コミットしていない設定のファイルがあります"
        text = f"`{folder}` に、{why}:\n```{status[:2000]}```"
        value = {"folder": str(folder)}
        if only and len(json.dumps({**value, "paths": only})) <= 2000:
            value["paths"] = only
        button = {"type": "button", "action_id": "setup_commit", "style": "primary",
                  "text": _plain("コミットする"), "value": json.dumps(value)}
        self._post(channel, text, _section(text) + [{"type": "actions", "elements": [button]}])

    def handle_commit(self, body: dict):
        """「コミットする」ボタン。"""
        self.host.reload_config()
        channel, user = (body.get("channel") or {}).get("id"), (body.get("user") or {}).get("id")
        if channel != self.host.admin_channel or not self.host.allowed(channel, user, "a setup button"):
            return None
        try:
            value = json.loads(body["actions"][0]["value"])
            folder, only = Path(value["folder"]), value.get("paths")
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            return None
        ts = (body.get("message") or {}).get("ts")
        if ts:
            self.client.chat_update(channel=channel, ts=ts, text=f"`{folder}` のコミットを実行します。", blocks=[])

        def work():
            if not any(p["folder"] == folder for p in core.list_agy_projects()):
                raise core.SetupError(f"登録されたプロジェクトのディレクトリではありません: {folder}")
            core.use_install(self.prefix, self.config_dir)
            paths = core.uncommitted(folder)
            if only:                                 # 示したファイルだけ
                paths = [p for p in only if isinstance(p, str) and p.split("/")[0] in core.GENERATED_PATHS
                         and ".." not in Path(p).parts
                         and core.project_git(folder, "status", "--porcelain", "--", p).stdout.strip()]
            if not paths:
                report.report("  [OK] コミットするものはありません")
            else:
                core.commit_generated(folder, paths)
        return self._job("コミット", work)

    # --- 画面の送信 ---
    def handle_view(self, body: dict) -> tuple:
        """(Slack への応答, 後で走らせる処理)。"""
        self.host.reload_config()
        view, user = body.get("view") or {}, (body.get("user") or {}).get("id")
        try:
            state = json.loads(view.get("private_metadata") or "{}")
            name = view["callback_id"][len(PREFIX):]
            handler = getattr(self, f"_submit_{name}")
        except (KeyError, ValueError, AttributeError):
            return CLOSE
        admin = state.get("admin")
        if admin != self.host.admin_channel or not self.host.allowed(admin, user, "a setup dialog"):
            return CLOSE
        channel = state.get("channel")
        if channel is not None and channel not in self.host.channel_map:
            return CLOSE
        values = _values(view)
        try:
            response, job = handler(state, values)
        except core.SetupError as exc:
            response, job = show(_view("done", "できません", _section(str(exc)), state, submit=None))
        except Exception:
            log.exception("setup dialog %s failed", name)
            response, job = show(_view("done", "エラー", _section("画面を作れませんでした。ブリッジのログを確認してください。"),
                                       state, submit=None))
        return self._moved(view, values, response, job)

    # --- 画面の移り変わり ---
    def _now_showing(self, view_id: "str | None", view: dict) -> None:
        if view_id:
            self._current.pop(view_id, None)
            self._current[view_id] = view
            while len(self._current) > MAX_DIALOGS:
                oldest = next(iter(self._current))
                self._current.pop(oldest)
                self._history.pop(oldest, None)

    def _moved(self, view: dict, values: dict, response: dict, job) -> tuple:
        """送信への応答に合わせて、履歴を進める。"""
        view_id, action = view.get("id"), response.get("response_action")
        if action == "errors":              # 戻った画面の block_id には番号がある
            ids = {_base(b.get("block_id")): b.get("block_id") for b in view.get("blocks") or []}
            response = {**response, "errors": {ids.get(k, k): v for k, v in response["errors"].items()}}
        elif action == "clear":
            self._history.pop(view_id, None)
            self._current.pop(view_id, None)
        elif action == "update":
            if view_id:
                self._history.setdefault(view_id, []).append((_without_back(view), values))
            shown = _with_back(response["view"])
            response = {**response, "view": shown}
            self._now_showing(view_id, shown)
            if job is None and _loading(shown):
                job = lambda: self._fill_models(view_id, shown)  # noqa: E731
        return response, job

    def _previous(self, frame: "tuple[dict, dict] | None", admin: str) -> dict:
        """履歴の 1 画面を、入力した値を入れて作り直す。履歴が無ければ(`new` / `status` で直接開いた、
        ブリッジを再起動した)、メニュー。"""
        if frame:
            view, values = frame
            name, state = view["callback_id"][len(PREFIX):], json.loads(view.get("private_metadata") or "{}")
            channel = state.get("channel")
            if channel is None or channel in self.host.channel_map:
                if name in ("new", "look"):         # モデルの欄は、選んでいたモデルに合わせて作り直す
                    entry = {} if name == "new" else self._entry(channel)
                    if "model" in values:
                        model = None if values["model"] in ("", NONE) else values["model"]
                        effort = values.get(f"effort:{model}"[:255]) or values.get("effort")
                        entry = {"model": model, "effort": None if effort == NONE else effort}
                    view = self._form(name, state, entry)
                return _filled(view, values)
        return self._menu_view({"admin": admin})

    def handle_back(self, body: dict) -> None:
        """「戻る」ボタン: 1 つ前の画面に差し替える。何段でも戻れる。"""
        self.host.reload_config()
        view, user = body.get("view") or {}, (body.get("user") or {}).get("id")
        try:
            admin = json.loads(view.get("private_metadata") or "{}").get("admin")
            view_id = view["id"]
        except (KeyError, ValueError, AttributeError):
            return
        if admin != self.host.admin_channel or not self.host.allowed(admin, user, "a setup dialog"):
            return
        stack = self._history.get(view_id) or []
        frame = stack.pop() if stack else None
        try:
            previous = self._previous(frame, admin)
        except Exception:
            log.exception("could not rebuild the previous setup dialog")
            previous = self._menu_view({"admin": admin})
        shown = _with_back(_renumbered(previous, str(next(self._numbers))))
        self._now_showing(view_id, shown)
        if not self._update_view(view_id, shown, view.get("hash")):
            if frame:
                stack.append(frame)
            return
        if _loading(shown):
            self._fill_models(view_id, shown)

    # --- 対象 ---
    def _channel_name(self, channel: str) -> str:
        if channel not in self._names:
            try:
                self._names[channel] = "#" + self.client.conversations_info(channel=channel)["channel"]["name"]
            except Exception:
                return channel
        return self._names[channel]

    def _entry(self, channel: str) -> dict:
        return dict(self.host.channel_map.get(channel) or {})

    def _record(self, channel: str) -> dict:
        """チャンネルに対応する agy のプロジェクト。"""
        project_id = self._entry(channel).get("project")
        found = next((p for p in core.list_agy_projects() if p["id"] == project_id), None)
        if found is None:
            raise core.SetupError(f"プロジェクト {project_id} が agy に登録されていません")
        return found

    def _folder(self, channel: str) -> Path:
        record = self._record(channel)
        problem = core.folder_problem(record["folder"], self.prefix, self.config_dir)
        if problem:
            raise core.SetupError(problem)
        return record["folder"]

    def _open(self, channel: str) -> "core.Project":
        record = self._record(channel)
        folder = self._folder(channel)
        return core.open_project(self.prefix, self.config_dir, folder, record)

    def _on_project(self, title: str, channel: str, act, notice: str):
        """チャンネルのプロジェクトに対する処理 1 つ。"""
        def work():
            project = self._open(channel)
            act(project)
            return {"folder": project.folder}
        return self._job(f"{title}（{self._channel_name(channel)}）", work, notify={channel: notice})

    def _write_entry(self, channel: str, **changes) -> None:
        entry = self._entry(channel)
        for key, value in changes.items():
            if value:
                entry[key] = value
            else:
                entry.pop(key, None)
        core.write_channel(self.config_path, channel, entry)

    # --- メニュー ---
    def _menu_view(self, state: dict) -> dict:
        return _view("menu", "agy の設定", [_select("op", "何をしますか", list(MENU), "status")], state)

    def _submit_menu(self, state, values):
        op = values.get("op")
        views = {"status": self._status_view, "new": self._new_view, "map": self._map_view,
                 "pick": self._pick_view, "root": self._root_view}
        return show(views[op](state)) if op in views else errors(op="選んでください")

    # --- 状態 ---
    def status_text(self) -> str:
        lines = [f"*親ディレクトリ:* `{core.current_projects_root(self.config_path) or '(未設定)'}`"]
        projects = {p["id"]: p for p in core.list_agy_projects()}
        catalog = tool_catalog.current()
        if not self.host.channel_map:
            lines.append("対応づけたチャンネルは、まだありません。")
        for channel, entry in self.host.channel_map.items():
            record = projects.get(entry.get("project"))
            folder = record["folder"] if record else None
            lines.append(f"\n*<#{channel}>* — " + (f"{record['name']} (`{folder}`)" if record else
                                                  f"未登録のプロジェクト {entry.get('project')}"))
            facts = [f"権限: {entry.get('permission_mode', 'ask')}",
                     f"自動コミット: {'オン' if entry.get('auto_commit') is True else 'オフ'}",
                     f"モデル: {entry.get('model', '既定')}" + (f" / {entry['effort']}" if entry.get("effort") else "")]
            if record and folder:
                facts += [f"Drive: {google_sa_mcp_setup.current_profile(folder) or 'なし'}",
                          f"カレンダー・メール: {', '.join(core.current_google_profiles(record['json'], self.prefix)) or 'なし'}",
                          f"認証情報: {core.current_cred_profile(folder) or 'なし'}"]
            facts.append("ツール: " + (", ".join(t for t in entry.get("tools") or [] if t in catalog) or "なし"))
            lines += [f"　・{fact}" for fact in facts]
            if entry.get("sandbox"):
                lines += _sandbox_lines(entry["sandbox"])
            if record:
                lines += [f"　:warning: {p}" for p in core.setup_problems(self.prefix, self.config_dir, folder)]
        mapped = {e.get("project") for e in self.host.channel_map.values()}
        rest = [p["name"] for p in projects.values() if p["id"] not in mapped]
        if rest:
            lines.append(f"\n*チャンネルに対応づけていないプロジェクト:* {', '.join(rest[:30])}")
        return "\n".join(lines)

    def _status_view(self, state):
        return _view("done", "状態", _section(self.status_text()), state, submit=None)

    # --- 見た目とモデル ---
    def _look_blocks(self, entry: dict, loading: bool = True) -> list:
        """`loading`: モデルの一覧がまだ無ければ、取得中と表示する(後で画面を差し替える)。"""
        blocks = [_text("display_name", "表示名（任意）", entry.get("display_name"), optional=True,
                        hint="投稿の見た目だけです。話しかける相手（メンション先）はボットのままです。"),
                  _text("icon_emoji", "アイコン絵文字（任意。英語の名前）", entry.get("icon_emoji"), optional=True)]
        _, models = agy_models.load_cache(self.config_dir)
        if not models and loading:
            return blocks + [{"type": "section", "block_id": LOADING, "text": {
                "type": "mrkdwn", "text": ":hourglass_flowing_sand: モデルの一覧を読み込んでいます…"}}]
        if not models:                       # 取得できなかった
            efforts = [(NONE, "指定しない"), *((e, e) for e in core.EFFORTS)]
            return blocks + [_text("model", "モデル（任意。一覧を取得できないので ID を入力）", entry.get("model"), optional=True),
                             _select("effort", "effort", efforts, entry.get("effort") or NONE)]
        known = agy_models.families(models)
        model, effort = agy_models.normalize(entry.get("model"), entry.get("effort"), known)
        if model and model not in known:          # agy の一覧に無くても、今の設定は残せる
            known = {model: {"label": model, "efforts": list(core.EFFORTS), "plain": True}, **known}
        options = [(NONE, "指定しない（agy の既定）"), *((m, f["label"]) for m, f in known.items())]
        select = _select("model", "モデル", options, model or NONE)
        select["dispatch_action"] = True          # 選び直すと、effort の欄を差し替える
        select["element"]["action_id"] = MODEL_ACTION
        blocks.append(select)
        family = known.get(model) if model else None
        if family and family["efforts"]:
            choices = ([(NONE, "指定しない")] if family["plain"] else []) + [(e, e) for e in family["efforts"]]
            current = effort if effort in family["efforts"] else (agy_models.default_effort(family) or NONE)
            # モデルごとに別の欄にする(Slack は、同じ欄の入力を引き継ぐ)
            blocks.append(_select(f"effort:{model}"[:255], "effort", choices, current))
        return blocks

    def _look_values(self, values: dict) -> "tuple[dict, dict]":
        """(エントリに反映する値, 入力の誤り)。空欄と「指定しない」は None。モデルの欄がまだ無い画面
        (読み込み中)からの送信では、model と effort は含めない(今の設定のまま)。"""
        keys = ["display_name", "icon_emoji"] + (["model"] if "model" in values else [])
        out = {k: (values.get(k) or "").strip() or None for k in keys}
        out = {k: None if v == NONE else v for k, v in out.items()}
        bad = {}
        if out["display_name"] and len(out["display_name"]) > 80:
            bad["display_name"] = "80 文字までです"
        if out["icon_emoji"]:
            if not core._EMOJI_RE.match(out["icon_emoji"]):
                bad["icon_emoji"] = "絵文字の英語の名前（例 robot_face）を入力してください"
            else:
                out["icon_emoji"] = f":{out['icon_emoji'].strip(':')}:"
        if "model" not in out:
            return out, bad
        model = out["model"]
        if model and not re.fullmatch(r"[A-Za-z0-9._ ()/-]{1,80}", model):
            bad["model"] = "モデル ID の形ではありません"
        known = agy_models.families(agy_models.load_cache(self.config_dir)[1])
        effort = values.get(f"effort:{model}"[:255], values.get("effort") if model not in known else None)
        effort = None if effort in (None, "", NONE) or not model else effort
        family = known.get(model)
        if family:
            if effort not in family["efforts"]:    # 欄の差し替えより先に送信された場合を含む
                effort = agy_models.default_effort(family)
        elif effort not in (None, *core.EFFORTS):
            effort = None
        out["effort"] = effort
        return out, bad

    def _fill_models(self, view_id: str, shown: dict) -> None:
        """読み込み中の画面に、モデルの欄を入れる。"""
        agy_models.get_models(self.config_dir, self.agy_bin, MODELS_TTL_SEC)
        if self._current.get(view_id, shown) is not shown:
            return                          # 待つ間に、別の画面に移った
        state = json.loads(shown["private_metadata"])
        name = shown["callback_id"][len(PREFIX):]
        entry = {} if name == "new" else self._entry(state["channel"])
        filled = _with_back(self._form(name, state, entry, loading=False))
        self._now_showing(view_id, filled)
        self._update_view(view_id, filled)

    def _update_view(self, view_id: str, view: dict, hash_: "str | None" = None) -> bool:
        try:
            self.client.views_update(view_id=view_id, view=view, **({"hash": hash_} if hash_ else {}))
        except Exception:
            log.warning("could not update a setup dialog (closed meanwhile?)", exc_info=True)
            return False
        return True

    def handle_model(self, body: dict) -> None:
        """モデルの選び直し: effort の欄を、そのモデルのものにする。"""
        self.host.reload_config()
        view, user = body.get("view") or {}, (body.get("user") or {}).get("id")
        try:
            state = json.loads(view.get("private_metadata") or "{}")
            name = view["callback_id"][len(PREFIX):]
            view_id = view["id"]
        except (KeyError, ValueError):
            return
        if name not in ("new", "look") or state.get("admin") != self.host.admin_channel \
                or not self.host.allowed(state.get("admin"), user, "a setup dialog"):
            return
        if name == "look" and state.get("channel") not in self.host.channel_map:
            return
        values = _values(view)
        model = values.get("model")
        model = None if model in (None, "", NONE) else model
        entry = {"display_name": values.get("display_name"), "icon_emoji": values.get("icon_emoji"), "model": model}
        if name == "look":
            saved = self._entry(state["channel"])
            known = agy_models.families(agy_models.load_cache(self.config_dir)[1])
            old, effort = agy_models.normalize(saved.get("model"), saved.get("effort"), known)
            if old == model:
                entry["effort"] = effort
        # 戻った画面なら、block_id の番号を保つ(変えると、入力中の値が消える)
        number = next((b["block_id"].rsplit("~", 1)[1] for b in view.get("blocks") or []
                       if "~" in (b.get("block_id") or "")), None)
        typed = {k: v for k, v in values.items() if k != "effort" and not k.startswith("effort:")}
        form = _filled(self._form(name, state, entry, loading=False), typed)
        shown = _with_back(_renumbered(form, number))
        self._now_showing(view_id, shown)
        self._update_view(view_id, shown, view.get("hash"))

    def _form(self, name: str, state: dict, entry: dict, loading: bool = True) -> dict:
        """モデルの欄がある画面(新規 / 見た目とモデル)。"""
        if name == "look":
            return _view("look", "見た目とモデル", self._look_blocks(entry, loading), state, submit="保存")
        blocks = [_text("name", "名前（チャンネル名・ディレクトリ名・プロジェクト名）",
                        hint="英小文字・数字・- _ 。非公開チャンネルを作って招待します。")]
        return _view("new", "新しいプロジェクト", blocks + self._look_blocks(entry, loading), state, submit="作る")

    # --- 新規 ---
    def _new_view(self, state):
        return self._form("new", state, {})

    def _submit_new(self, state, values):
        name = values.get("name", "")
        look, bad = self._look_values(values)
        problem = core.new_project_problem(name, self.config_path)
        if problem:
            bad["name"] = problem
        if bad:
            return errors(**bad)
        return start(self._job(f"新しいプロジェクト {name}", lambda: self._create(name, look)))

    def _create(self, name: str, look: dict) -> dict:
        problem = core.new_project_problem(name, self.config_path)
        if problem:
            raise core.SetupError(problem)

        def make(channel):
            target = core.create_project(self.config_path, name, self.prefix)
            project = core.open_project(self.prefix, self.config_dir, target)
            core.place_files(SlackConfirm(), project, self.prefix, self.config_dir)
            core.write_channel(self.config_path, channel, {"project": project.id, "auto_commit": True,
                                                           **{k: v for k, v in look.items() if v}})
            return project
        channel, project = self._in_new_channel(name, make)
        return {"folder": project.folder, "notify": {channel: self._mapped_notice(project.name)}}

    def _in_new_channel(self, name: str, act) -> tuple:
        """非公開チャンネルを作って owner を招待し、`act(チャンネル)` をする。(チャンネル, act の戻り値)。"""
        try:
            channel = self.client.conversations_create(name=name, is_private=True)["channel"]["id"]
        except Exception as exc:
            raise core.SetupError(f"チャンネルを作れません（同じ名前がある、またはスコープ groups:write が無い）: {exc}") from None
        report.report(f"  [作成] 非公開チャンネル #{name}")
        try:
            self.client.conversations_invite(channel=channel, users=self.host.owner)
            return channel, act(channel)
        except Exception:
            report.report(f"  [注意] 途中で止まりました。作ったチャンネル #{name} は残っています")
            raise

    def _mapped_notice(self, project_name: str) -> str:
        return (f"このチャンネルは、プロジェクト「{project_name}」に対応づけました。"
                f"<@{self.host.self_user_id}> にメンションして話しかけてください。")

    # --- 既存の対応づけ ---
    def _map_view(self, state):
        projects = [(p["id"], f"{p['name']}（{p['folder']}）") for p in core.list_agy_projects()
                    if p["folder"] and p["id"] != "default-cli-project"]
        if not projects:
            return _view("done", "対応づけ", _section("agy に登録されたプロジェクトがありません。"), state, submit=None)
        how = _select("how", "チャンネル", [("new", "新しい非公開チャンネルを作る"), ("existing", "既にあるチャンネルを選ぶ")],
                      "new")
        name = _text("name", "新しいチャンネルの名前（作る場合）", optional=True,
                     hint="空欄なら、プロジェクト名から付けます。英小文字・数字・- _")
        channel = {"type": "input", "block_id": "target", "optional": True,
                   "label": _plain("既にあるチャンネル（選ぶ場合。先にボットを招待してください）", 2000),
                   "element": {"type": "conversations_select", "action_id": "v",
                               "filter": {"include": ["private"]}}}
        return _view("map", "対応づけ", [_select("project", "プロジェクト", projects), how, name, channel], state)

    def _submit_map(self, state, values):
        target, project_id = values.get("target"), values.get("project")
        how = values.get("how") or ("existing" if target else "new")
        record = next((p for p in core.list_agy_projects() if p["id"] == project_id), None)
        if record is None:
            return errors(project="プロジェクトがありません")
        problem = core.folder_problem(record["folder"], self.prefix, self.config_dir)
        if problem:
            return errors(project=problem[:150])
        if [c for c in core.mapped_channels(self.config_dir, project_id) if c != target]:
            return errors(project="このプロジェクトは、すでに別のチャンネルに対応づけています（1 つのプロジェクトに、チャンネルは 1 つです）")
        placing = "ディレクトリに、ルールの設定、`.gitignore` の追記、コミット検査のフックを置きます" \
                  "（git でなければ `git init` し、設定ファイルは自動でコミットします）。"
        project = f"プロジェクト「{record['name']}」(`{record['folder']}`)"
        if how == "new":
            name = values.get("name") or core.channel_name_for(record["name"])
            if not name or not core.NEW_NAME_RE.match(name):
                return errors(name="チャンネル名を、英小文字・数字・- _ で入力してください")
            state = {**state, "op": "map", "name": name, "project": project_id}
            return show(self._confirm_view(state, f"非公開チャンネル #{name} を作って招待し、{project} に対応づけます。\n{placing}"))
        if not target or target == self.host.admin_channel:
            return errors(target="管理チャンネル以外の非公開チャンネルを選んでください")
        problem = self._private_problem(self.host.owner, target)
        if problem:
            return errors(target=f"使えません。ボットを招待して、他の人がいないことを確かめてください（{problem}）"[:150])
        state = {**state, "op": "map", "target": target, "project": project_id}
        old = self.host.channel_map.get(target)
        text = f"<#{target}> を、{project} に対応づけます。\n{placing}"
        if old:
            text += f"\n:warning: このチャンネルは、いま別のプロジェクト（{old.get('project')}）に対応づいています。"
        return show(self._confirm_view(state, text))

    def _do_map(self, state):
        target, project_id, name = state.get("target"), state["project"], state.get("name")

        def checked():
            record = next((p for p in core.list_agy_projects() if p["id"] == project_id), None)
            if record is None or (target is not None and target == self.host.admin_channel):
                raise core.SetupError("対応づけられません")
            if [c for c in core.mapped_channels(self.config_dir, project_id) if c != target]:
                raise core.SetupError("このプロジェクトは、すでに別のチャンネルに対応づけています")
            problem = core.folder_problem(record["folder"], self.prefix, self.config_dir) \
                or (self._private_problem(self.host.owner, target) if target else None)
            if problem:
                raise core.SetupError(problem)
            return record

        def attach(channel, record):
            project = core.open_project(self.prefix, self.config_dir, record["folder"], record)
            core.place_files(SlackConfirm(), project, self.prefix, self.config_dir)
            old = self._entry(channel)
            kept = {k: v for k, v in old.items() if k in ("display_name", "icon_emoji", "icon_url", "model", "effort")}
            # 権限を緩める設定やツールは、別のプロジェクトに引き継がない
            if old.get("project") == project_id:
                kept = old
            if project.git_inited:
                kept = {**kept, "auto_commit": True}
            core.write_channel(self.config_path, channel, {**kept, "project": project_id})
            return project

        def work():
            record = checked()
            if target:
                channel, project = target, attach(target, record)
            else:
                channel, project = self._in_new_channel(name, lambda c: attach(c, record))
            return {"folder": project.folder, "notify": {channel: self._mapped_notice(project.name)}}
        return self._job("対応づけ", work)

    # --- 確認 ---
    def _confirm_view(self, state: dict, text: str, submit: str = "実行する") -> dict:
        return _view("confirm", "確認", _section(text), state, submit=submit)

    def _submit_confirm(self, state, values):
        handler = getattr(self, f"_do_{state.get('op')}", None)
        return start(handler(state)) if handler else CLOSE

    # --- チャンネルの設定 ---
    def _pick_view(self, state):
        if not self.host.channel_map:
            return _view("done", "チャンネルの設定", _section("対応づけたチャンネルがありません。"), state, submit=None)
        options = [(c, self._channel_name(c)) for c in list(self.host.channel_map)[:MAX_OPTIONS]]
        return _view("pick", "チャンネルの設定", [_select("target", "チャンネル", options),
                                              _select("op", "設定", list(CHANNEL_MENU), "look")], state)

    def _submit_pick(self, state, values):
        channel, op = values.get("target"), values.get("op")
        if channel not in self.host.channel_map:
            return errors(target="選んでください")
        view = getattr(self, f"_{op}_view", None) if op in dict(CHANNEL_MENU) else None
        return show(view({**state, "channel": channel})) if view else errors(op="選んでください")

    def _look_view(self, state):
        return self._form("look", state, self._entry(state["channel"]))

    def _submit_look(self, state, values):
        look, bad = self._look_values(values)
        if bad:
            return errors(**bad)
        channel = state["channel"]
        model, effort = (look.get("model"), look.get("effort")) if "model" in look \
            else (self._entry(channel).get("model"), self._entry(channel).get("effort"))
        return start(self._job(f"見た目とモデル（{self._channel_name(channel)}）",
                               lambda: self._write_entry(channel, **look),
                               notify={channel: f"モデル: {model or '既定'}" + (f" / {effort}" if effort else "")}))

    def _profile_label(self, profile: str, channel: str) -> str:
        """Google Drive 等のプロファイルの呼び方。名前はプロジェクト ID のことが多いので、使っている
        プロジェクトと、サービスアカウント名(メールアドレスの @ より前)で示す。"""
        project_id = self._entry(channel).get("project")
        email = google_sa_mcp_setup.service_account_email(profile)
        account = email.split("@")[0] if email else profile
        if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}", account):
            account = account[:8]      # UUID は先頭だけ。ふつうの名前は全部出す
        users = core.profile_users(profile, project_id)
        if profile == core.default_profile_name(project_id or "") or (
                not users and profile == google_sa_mcp_setup.current_profile(self._folder(channel))):
            who = "このプロジェクト専用"
        elif users:
            name = users[0] if len(users[0]) <= 25 else users[0][:24] + "…"
            who = f"「{name}」" + (f"ほか{len(users) - 1}件" if len(users) > 1 else "") + "と同じ"
        else:
            who = "未割当て"
        return f"{who}（{account}）"

    def _drive_view(self, state):
        channel = state["channel"]
        current = google_sa_mcp_setup.current_profile(self._folder(channel))
        options = [(NONE, "使わない"), *((p, self._profile_label(p, channel)) for p in google_sa_mcp_setup.list_profiles())]
        blocks = _section("プロファイル（サービスアカウントの鍵）の作成は、マシンにログインして行います。") + \
            [_select("profile", "プロファイル", options, current or NONE)]
        return _view("drive", "Google Drive 等", blocks, state, submit="保存")

    def _submit_drive(self, state, values):
        channel, profile = state["channel"], values.get("profile")
        if profile != NONE and profile not in google_sa_mcp_setup.list_profiles():
            return errors(profile="選んでください")
        if profile == NONE:
            return start(self._on_project("Google Drive 等を外す", channel, core.detach_drive,
                                          "Google Drive 等は使えなくなりました"))
        label = self._profile_label(profile, channel)
        return start(self._on_project("Google Drive 等の設定", channel,
                                      lambda project: core.attach_drive(SlackConfirm(), project, profile),
                                      f"Google Drive 等を使えるようになりました（プロファイル: {label}）"))

    def _google_profiles(self) -> "list[str]":
        directory = self.config_dir / "google"
        return sorted(p.stem for p in directory.glob("*.json") if core._PROFILE_NAME_RE.match(p.stem)) \
            if directory.is_dir() else []

    def _google_view(self, state):
        record = self._record(state["channel"])
        current = core.current_google_profiles(record["json"], self.prefix)
        options = [(f"add:{p}", f"追加する: {p}") for p in self._google_profiles() if p not in current]
        options += [(f"remove:{p}", f"外す: {p}") for p in current]
        if not options:
            return _view("done", "カレンダー・メール", _section("用意されたプロファイルがありません。マシンにログインして作ってください。"),
                         state, submit=None)
        return _view("google", "カレンダー・メール", [_select("change", "プロファイル", options)], state, submit="保存")

    def _submit_google(self, state, values):
        action, _, profile = (values.get("change") or "").partition(":")
        channel = state["channel"]
        if action not in ("add", "remove") or not core._PROFILE_NAME_RE.match(profile):
            return errors(change="選んでください")

        def act(project):
            if action == "remove":
                core.detach_google(SlackConfirm(), project, self.prefix, self.config_dir, profile)
                return
            policy = core.read_google_policy(self.config_dir, profile)
            if policy is None:
                raise core.SetupError(f"プロファイル {profile} を読めません")
            core.attach_google(SlackConfirm(), project, self.prefix, self.config_dir, policy)
        verb = "追加" if action == "add" else "削除"
        return start(self._on_project(f"カレンダー・メールのプロファイルの{verb}", channel, act,
                                      f"カレンダー・メールのプロファイル {profile} を{verb}しました"))

    def _write_view(self, state):
        record = self._record(state["channel"])
        current = core.current_google_profiles(record["json"], self.prefix)
        if not current:
            return _view("done", "書き込みの許可", _section("このプロジェクトは、カレンダー・メールのプロファイルを使っていません。"),
                         state, submit=None)
        blocks = [_select("profile", "プロファイル", [(p, p) for p in current], current[0]),
                  _select("mode", "予定の作成・変更・削除、メールの下書き",
                          [("confirm", "毎回、確認する"), ("allow", "確認なしで実行できるようにする（恒久許可）")], "confirm")]
        return _view("write", "書き込みの許可", blocks, state)

    def _submit_write(self, state, values):
        profile, mode = values.get("profile"), values.get("mode")
        if mode not in ("confirm", "allow") or not core._PROFILE_NAME_RE.match(profile or ""):
            return errors(mode="選んでください")
        users = core.projects_using_google(self.prefix, profile)
        text = f"プロファイル `{profile}` の書き込みを、" + \
               ("*確認なしで実行できるようにします（恒久許可）*。" if mode == "allow" else "毎回の確認にします。") + \
               "\n影響するプロジェクト: " + (", ".join(p["name"] for p in users) or "なし")
        return show(self._confirm_view({**state, "op": "write", "profile": profile, "mode": mode}, text))

    def _do_write(self, state):
        profile, mode = state["profile"], state["mode"]

        def work():
            core.use_install(self.prefix, self.config_dir)
            users = core.set_google_write_mode(SlackConfirm(), self.prefix, self.config_dir, profile, mode)
            ids = {p["id"] for p in users}
            text = f"カレンダー・メール（{profile}）の書き込みは、" + ("確認なしで実行できます" if mode == "allow" else "毎回確認します")
            return {"notify": {c: text for c, e in self.host.channel_map.items() if e.get("project") in ids}}
        return self._job(f"書き込みの許可（{profile}）", work)

    def _cred_view(self, state):
        current = core.current_cred_profile(self._folder(state["channel"]))
        options = [(NONE, "使わない"), *((p, p) for p in core.cred_profile_names(self.config_dir))]
        blocks = _section("値の入力は、マシンにログインして行います。ここでは、用意したプロファイルを選びます。") + \
            [_select("profile", "プロファイル", options, current or NONE)]
        return _view("cred", "認証情報", blocks, state, submit="保存")

    def _submit_cred(self, state, values):
        channel, profile = state["channel"], values.get("profile")
        if profile == NONE:
            return start(self._on_project("認証情報を外す", channel,
                                          lambda p: core.detach_credentials(SlackConfirm(), p),
                                          "認証情報のプロファイルは使わなくなりました"))
        if profile not in core.cred_profile_names(self.config_dir):
            return errors(profile="選んでください")

        def act(project):
            try:
                names = list(cred_profiles.read_profile(cred_profiles.profile_path(profile, str(self.config_dir))))
            except cred_profiles.ProfileError as exc:
                raise core.SetupError(str(exc)) from None
            core.attach_credentials(SlackConfirm(), project, self.prefix, profile, names)
        return start(self._on_project("認証情報の設定", channel, act, f"認証情報のプロファイル {profile} を使います"))

    def _env_view(self, state):
        blocks = _section("秘密の値は書けません。`op://…` のような参照や、秘密ではない設定値を書きます。"
                          "コミットはせず、`.gitignore` に入れます。") + [
            _text("name", "名前（大文字・数字・_）"),
            _text("value", "値（空欄なら、その名前の行を削除）", optional=True)]
        return _view("env", ".env", blocks, state)

    def _submit_env(self, state, values):
        name, value = values.get("name", ""), values.get("value") or None
        problem = core.env_entry_problem(name, value)
        if problem:
            return errors(**{"name" if core.env_entry_problem(name, None) else "value": problem[:150]})
        state = {**state, "op": "env", "name": name, "value": value}
        if value and not value.startswith("op://"):
            return show(self._confirm_view(state, f"参照（op://…）ではない値を書きます。秘密の値でないことを確かめてください。\n"
                                                  f"`{name}` = `{value}`"))
        return start(self._do_env(state))

    def _do_env(self, state):
        channel, name, value = state["channel"], state["name"], state.get("value")
        return self._job(f".env の{'削除' if value is None else '追記'}（{self._channel_name(channel)}）",
                         lambda: core.edit_env(self._open(channel).folder, name, value))

    def _mode_view(self, state):
        current = self._entry(state["channel"]).get("permission_mode", "ask")
        options = [("ask", "ask: 許可が要る操作は、ボタンで確認する"), ("relaxed", "relaxed: 確認せずに実行する")]
        return _view("mode", "権限の確認", [_select("mode", "モード", options, current)], state)

    def _submit_mode(self, state, values):
        mode = values.get("mode")
        if mode not in ("ask", "relaxed"):
            return errors(mode="選んでください")
        state = {**state, "op": "mode", "mode": mode}
        if mode == "relaxed":
            return show(self._confirm_view(state, f":warning: <#{state['channel']}> を *relaxed* にします。agy は何も確認せずに"
                                                  "実行し、拒否ルールも効きません。境界は隔離（bwrap）だけになります。"))
        return start(self._do_mode(state))

    def _do_mode(self, state):
        channel, mode = state["channel"], state["mode"]
        return self._job(f"権限の確認を {mode} に（{self._channel_name(channel)}）",
                         lambda: self._write_entry(channel, permission_mode=mode),
                         notify={channel: f"権限の確認は {mode} になりました（次の実行から）"})

    def _autocommit_view(self, state):
        current = "on" if self._entry(state["channel"]).get("auto_commit") is True else "off"
        options = [("on", "自動: ブリッジが変えた分は、確認せずにコミットする"), ("off", "確認: ボタンを押すまでコミットしない")]
        blocks = _section("`/agy-setup` で設定ファイル（`.agents/`、`.gitignore`）を変えた時の扱いです。"
                          "ほかの人やエージェントの変更は、自動ではコミットしません。権限の確認（ask / relaxed）とは別の設定です。")
        return _view("autocommit", "自動コミット", blocks + [_select("auto", "コミット", options, current)], state,
                     submit="保存")

    def _submit_autocommit(self, state, values):
        choice, channel = values.get("auto"), state["channel"]
        if choice not in ("on", "off"):
            return errors(auto="選んでください")
        return start(self._job(f"自動コミットを {'オン' if choice == 'on' else 'オフ'} に（{self._channel_name(channel)}）",
                               lambda: self._write_entry(channel, auto_commit=choice == "on")))

    def _refresh_view(self, state):
        folder = self._folder(state["channel"])
        return self._confirm_view({**state, "op": "refresh"}, f"`{folder}` のルールの設定、`.gitignore`、フックを置き直します。")

    def _do_refresh(self, state):
        channel = state["channel"]

        def work():
            project = self._open(channel)
            core.place_files(SlackConfirm(), project, self.prefix, self.config_dir)
            return {"folder": project.folder}
        return self._job(f"置き直し（{self._channel_name(channel)}）", work)

    def _unmap_view(self, state):
        return self._confirm_view({**state, "op": "unmap"},
                                  f"<#{state['channel']}> の対応づけを外します。プロジェクトとチャンネルは残ります。")

    def _do_unmap(self, state):
        channel = state["channel"]
        return self._job(f"対応づけを外す（{self._channel_name(channel)}）",
                         lambda: core.remove_channel(self.config_path, channel),
                         notify={channel: "このチャンネルは、プロジェクトとの対応づけを外しました"})

    # --- ツール ---
    def _tools_view(self, state):
        used = self._entry(state["channel"]).get("tools") or []
        options = []
        for name, entry in tool_catalog.current().items():
            if not tool_catalog.supported(entry):
                continue
            if name in used:
                options.append((f"remove:{name}", f"このプロジェクトで使うのをやめる: {name}"))
            else:
                mark = "導入済み" if tool_catalog.installed(entry) else "未導入"
                options.append((f"add:{name}", f"使えるようにする: {name}（{mark}）"))
        if not options:
            why = ("この OS で使えるツールの定義がありません。" if tool_catalog.installable_path().exists() else
                   "ツールの定義が、まだこのマシンにありません。端末でインストーラを `--enable-tool-install` 付きで"
                   "実行して、準備してください。")
            return _view("done", "ツール", _section(why), state, submit=None)
        return _view("tools", "ツール", [_select("change", "ツール", options)], state)

    def _submit_tools(self, state, values):
        action, _, name = (values.get("change") or "").partition(":")
        entry = tool_catalog.current().get(name)
        if action not in ("add", "remove") or entry is None or not tool_catalog.supported(entry):
            return errors(change="選んでください")
        state = {**state, "op": "tools", "action": action, "tool": name}
        if action == "remove":
            return start(self._do_tools(state))
        text = f"*{entry['title']}* を、<#{state['channel']}> のプロジェクトで使えるようにします。\n"
        if not tool_catalog.installed(entry):
            text += f":package: このマシンに導入します: {entry.get('packages', name)}（管理者権限の専用コマンドを使います）\n"
        extra = entry.get("sandbox") or {}
        if extra:
            text += ":warning: このプロジェクトの隔離に追加します: " + "、".join(
                f"{'書き込み' if k == 'rw' else '読み取り'} `{p}`" for k, paths in extra.items() for p in paths)
        else:
            text += "隔離への追加はありません。"
        return show(self._confirm_view(state, text))

    def _do_tools(self, state):
        channel, action, name = state["channel"], state["action"], state["tool"]

        def work():
            catalog = tool_catalog.current()
            entry = catalog.get(name)
            if entry is None or not tool_catalog.supported(entry):
                raise core.SetupError(f"使えないツールです: {name}")
            if action == "add" and not tool_catalog.installed(entry):
                ok, output = tool_catalog.install(name)
                log.info("installing the tool %s (ok=%s):\n%s", name, ok, output)
                if not ok or not tool_catalog.installed(entry):
                    report.report(tool_catalog.failure_excerpt(output) or "（出力はありません）")
                    why = "" if not ok else "（導入の処理は終わりましたが、使える状態になっていません）"
                    raise core.SetupError(f"{name} を導入できませんでした{why}。詳しくはブリッジのログを見てください")
                report.report(f"  [導入] {name} を導入しました（パッケージ: {entry.get('packages', name)}）")
            used = [t for t in self._entry(channel).get("tools") or [] if t != name]
            if action == "add":
                used.append(name)
            folder = self._folder(channel)
            self._write_entry(channel, tools=used)
            self._write_tool_rules(folder, used, catalog)
            return {"folder": folder}
        verb = "使えるようになりました" if action == "add" else "使わなくなりました"
        return self._job(f"ツール {name}（{self._channel_name(channel)}）", work,
                         notify={channel: f"ツール {name} を{verb}"})

    def _write_tool_rules(self, folder: Path, used: list, catalog: dict) -> None:
        rel = core.RULES_DIR / "tools.md"
        try:
            old = safe_files.read(folder, rel)
        except safe_files.Unsafe as exc:
            raise core.SetupError(str(exc)) from None
        if old is not None and tool_catalog.RULES_MARK.encode() not in old:
            report.report(f"  [スキップ] {rel} は、ここで作ったものではないので、変更しません")
        elif used:
            core.put(folder, rel, tool_catalog.rules_text(used, catalog))
            report.report(f"  [書込] 使えるツールを {rel} に書きました")
        elif old is not None:
            core.drop(folder, rel)
            report.report(f"  [削除] {rel}")

    # --- 親ディレクトリ ---
    def _root_view(self, state):
        current = core.current_projects_root(self.config_path)
        return _view("root", "親ディレクトリ", [_text("root", "新しいプロジェクトを作る親ディレクトリ", str(current or ""))], state)

    def _submit_root(self, state, values):
        root = values.get("root", "")
        problem = core.projects_root_problem(root, self.prefix, self.config_dir) if root else "入力してください"
        if problem:
            return errors(root=problem[:150])
        return show(self._confirm_view({**state, "op": "root", "root": root},
                                       f"これから作るプロジェクトの置き場を `{os.path.expanduser(root)}` にします。"))

    def _do_root(self, state):
        return self._job("親ディレクトリの変更",
                         lambda: core.set_projects_root(self.config_path, state["root"], self.prefix))
