"""deepl-quick — DeepL API 桌面翻译小窗
置顶无边框小窗：输入文本（源语言自动检测），勾选的常驻目标语一键翻译，逐语种一键复制。
数据纯本地（脚本同目录 config.json / cache.json / history.json；密钥独立存 .deepl-key，绝不入库）。
额度纪律：缓存优先（命中零调用）、默认手动触发（Ctrl+Enter）、456 额度耗尽绝不重试、429/529 退避重试。
用法：双击运行；`python deepl_quick.pyw --smoke` 为自检模式（重定向数据文件到临时目录、不发网络请求）；
`--minimized` 启动即缩成贴边药丸（开机自启命令自带此参数，开关在设置弹窗）；
`--watchdog-check` 为看门狗短命检查模式（计划任务触发：判活→读取证日志→该拉就拉→即退，开关在设置弹窗）。
界面语言默认跟随 Windows 系统（可强制 中文/English，设置弹窗切换，即时生效）。
"""
import ctypes
import hashlib
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import winreg
from datetime import datetime
import tkinter as tk
import tkinter.font as tkfont
from tkinter import messagebox

APP_VERSION = "0.3.10"

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
KEY_FILE = os.path.join(APP_DIR, ".deepl-key")
CACHE_FILE = os.path.join(APP_DIR, "cache.json")
HISTORY_FILE = os.path.join(APP_DIR, "history.json")

HOST_FREE = "https://api-free.deepl.com"   # 免费档（key 以 :fx 结尾）
HOST_PRO = "https://api.deepl.com"         # 付费档
REQUEST_TIMEOUT = 30
RETRY_DELAYS = (1, 2)                      # 429/529 退避重试间隔（秒）
CACHE_MAX = 3000
HISTORY_MAX = 500
AUTO_DELAY_MS = 1500                       # 防抖自动翻译：输入停止后延迟
TARGETS_MAX = 16                           # 常驻目标语上限（防卡片列表失控；P-015 拍板放宽）
RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"  # 开机自启落点（HKCU，免管理员）
AUTOSTART_NAME = "deepl-quick"             # Run 键值名（任务管理器「启动应用」页显示这个名字）
CRASH_LOG = os.path.join(tempfile.gettempdir(), "dq_exit.log")   # 取证日志（U-006 方案 A）
SINGLE_INSTANCE_MUTEX = "deepl_quick_singleton"                  # 防双开互斥名（判活也用它——U-007）
WATCHDOG_TASK_NAME = r"\deepl-quick\watchdog"                    # 计划任务路径（任务计划程序可见，透明）
WATCHDOG_INTERVAL_MIN = 30                                       # 周期兜底检查间隔（分钟）


def _crashlog(msg):
    """取证日志（U-006 方案 A）：pythonw 静默退出不留任何系统痕迹，
    启动/回调异常/致命错误/干净退出逐行落 %TEMP%\\dq_exit.log，死后可尸检。"""
    try:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{ts} pid={os.getpid()}] v{APP_VERSION} {msg}\n")
    except OSError:
        pass


def _clamp_xy(x, y, w, h, sw, sh):
    """把窗口坐标夹回主屏内（纯函数，U-006 方案 B；分辨率变化/RDP 重连后自愈）。"""
    x = max(0, min(int(x), int(sw) - int(w)))
    y = max(0, min(int(y), int(sh) - int(h)))
    return x, y

FONT = "Microsoft YaHei UI"
W, H = 560, 620
PILL_H = 30                # 贴边药丸高度（宽度按文字实测自适应，不写死）
BG = "#f2f3f5"
TITLE_BG = "#2f3640"
CARD_BG = "#e8eaf0"
ERR_FG = "#c0392b"
OK_FG = "#27ae60"

# 兜底目标语清单（动态拉取失败时使用；code 为 DeepL target 语言码。
# 语言名用原生名——U-005 拍板：目标语名称是「内容」不是「界面」，原生名天然免翻译；
# 动态拉取的清单里 DeepL 只给英文名，故 35 语兜底之外的新语种显示英文名）
FALLBACK_LANGS = [
    ("AR", "العربية"), ("BG", "Български"), ("CS", "Čeština"), ("DA", "Dansk"),
    ("DE", "Deutsch"), ("EL", "Ελληνικά"), ("EN-US", "English (US)"), ("EN-GB", "English (UK)"),
    ("ES", "Español"), ("ET", "Eesti"), ("FI", "Suomi"), ("FR", "Français"),
    ("HE", "עברית"), ("HU", "Magyar"), ("ID", "Bahasa Indonesia"), ("IT", "Italiano"),
    ("JA", "日本語"), ("KO", "한국어"), ("LT", "Lietuvių"), ("LV", "Latviešu"),
    ("NB", "Norsk bokmål"), ("NL", "Nederlands"), ("PL", "Polski"), ("PT-BR", "Português (BR)"),
    ("PT-PT", "Português (PT)"), ("RO", "Română"), ("RU", "Русский"), ("SK", "Slovenčina"),
    ("SL", "Slovenščina"), ("SV", "Svenska"), ("TH", "ไทย"), ("TR", "Türkçe"),
    ("UK", "Українська"), ("VI", "Tiếng Việt"), ("ZH", "简体中文"),
]
LANG_NAMES = dict(FALLBACK_LANGS)
LANG_NAMES.update({"EN": "English", "PT": "Português", "ZH": "简体中文"})
DEFAULT_TARGETS = ["EN-US", "JA", "ZH"]

DEFAULT_CONFIG = {
    "window": {},                 # x / y / w / h，记忆窗口位置尺寸
    "pill_y": 120,                # 贴边药丸的纵向位置（屏幕右缘）
    "targets": list(DEFAULT_TARGETS),
    "save_history": True,
    "clear_cache_on_exit": False,  # P-017 隐私开关：下次启动清空缓存（含崩溃残留）
    "clear_history_on_exit": False,  # P-017 隐私开关：下次启动清空历史（含崩溃残留）
    "model_quality": False,       # True → model_type=quality_optimized（next-gen 高质量）
    "auto_translate": False,      # 输入防抖自动翻译（已确认默认关）
    "topmost": True,
    "host_mode": "auto",          # auto / free / pro
    "ui_lang": "auto",            # auto / zh / en —— 界面语言（U-005；auto 跟随系统 UI 语言）
    "watchdog_enabled": False,    # U-007 看门狗保活：默认关（勾选即知情同意），登记计划任务
}


# ---------------------------------------------------------------- 界面文案 i18n（U-005 拍板方案 A：内嵌字符串表，单文件零依赖）

STRINGS_ZH = {
    # ---- 主窗
    "status_ready": "就绪",
    "app_ready_hint": "就绪——鼠标离开自动缩成贴边药丸，移上去展开；Ctrl+Enter 翻译",
    "app_ready_nokey": "尚未设置 API Key：点标题栏「设」粘贴你的 DeepL key",
    "btn_translate": "翻译",
    "btn_translating": "翻译中…",
    "btn_clear": "清空",
    "btn_copy_all": "复制全部",
    "add_lang": "＋语言",
    "card_pending": "待翻译",
    "card_cached": "缓存命中 · 零消耗",
    "card_chars": "{n} 字符",
    "card_failed": "失败",
    "card_quota_out": "额度耗尽",
    "card_paused": "已暂停（不参与翻译）",
    "status_all_paused": "目标语已全部暂停——点卡片上的 ▶ 恢复",
    "done": "完成",
    "status_copied": "已复制到剪贴板",
    "status_translating_progress": "翻译中 {i}/{n} …",
    "status_langs_refreshed": "语言清单已刷新：共 {n} 门",
    "status_langs_fetching": "正在拉取语言清单…",
    "status_langs_need_key": "先设置 key 才能拉取在线语言清单",
    "status_langs_failed": "拉取失败：{e}",
    "status_input_empty": "先输入要翻译的文本",
    "status_need_key": "尚未设置 API Key：在设置里粘贴你的 DeepL key",
    "status_need_target": "请先勾选至少一门目标语言",
    "status_settings_saved": "设置已保存",
    "status_ui_lang_switched": "设置已保存，界面语言已切换",
    "status_autostart_fail": "已保存，但开机自启写入失败：{e}",
    "status_key_deleted": "已删除本机 key",
    "status_history_cleared": "历史记录已清空",
    "status_cache_cleared": "翻译缓存已清空",
    "usage_nokey": "未设置 key",
    "hint_detected": "检测: {lang}",
    "hint_cache_all": "全部命中缓存，本次零消耗",
    "hint_estimate": "预计消耗 ≈{total} 字符（{chars}×{langs} 语）",
    # ---- 设置弹窗
    "dlg_settings": "设置",
    "settings_key_hint": "粘贴后点「保存设置」覆盖旧 key；点「删除 key」移除。key 只存本地 .deepl-key，绝不入库。",
    "host_auto": "自动（:fx 后缀）",
    "host_free": "免费档 api-free",
    "host_pro": "付费 api.deepl",
    "sec_behavior": "行为",
    "sec_ui_lang": "界面语言",
    "ui_auto": "自动（跟随系统）",
    "chk_history": "保存历史记录（历史即翻译缓存）",
    "chk_quality": "高质量模式（next-gen 模型，质量优先）",
    "chk_auto": "输入停止后自动翻译（防抖 1.5s）",
    "chk_topmost": "窗口置顶",
    "chk_autostart": "开机自启（登录后缩成右缘药丸）",
    "chk_clear_cache": "重启时清空翻译缓存（隐私）",
    "chk_clear_history": "重启时清空历史记录（隐私）",
    "chk_watchdog": "看门狗保活（进程意外死亡后自动拉起）",
    "wd_state_line": "看门狗任务：{state}",
    "wd_registered": "已注册（每 30 分钟/待机唤醒时检查）",
    "wd_missing": "未注册",
    "wd_unknown": "查询失败",
    "status_watchdog_fail": "已保存，但看门狗任务写入失败：{e}",
    "btn_save": "保存设置",
    "btn_delete_key": "删除 key",
    "btn_clear_history": "清空历史",
    "btn_clear_cache": "清空缓存",
    "btn_refresh_langs": "刷新语言清单",
    "btn_close": "关闭",
    "btn_ok": "确定",
    # ---- 提示框
    "mb_notice": "提示",
    "mb_delete_key": "确定删除本机保存的 API key？（不影响你的 DeepL 账号，仅清掉本地 .deepl-key）",
    "mb_clear_hist": "确定清空全部 {n} 条历史记录？（不影响翻译缓存）",
    "mb_clear_cache": "确定清空翻译缓存？（缓存命中可省额度，清空后重复翻译将重新计费）",
    "mb_targets_max": "常驻目标语最多 {n} 个（保持界面干净）",
    # ---- 语言选择器
    "dlg_picker": "选择常驻目标语言",
    "lbl_search": "搜索：",
    "lbl_selected": "已选 {n}/{max}（点列表行勾选/取消）",
    # ---- 历史弹窗
    "dlg_history": "历史记录（最近 {n} 条）",
    "hist_disabled": "当前已关闭历史记录（设置里可开启）",
    "hist_backfill": "双击条目回填原文",
    # ---- key 掩码 / 用量 / 复制格式
    "key_not_set": "未设置",
    "key_set": "已设置（…{tail}）",
    "usage_pct": "{c}/{l}（{p}%）",
    "copy_all_line": "【{name}】{text}",
    # ---- API 错误文案（classify_http_error / api_request）
    "err_quota": "额度已用完（本月配额耗尽），下月再试或升级套餐——已停止本次任务",
    "err_overload": "DeepL 过载/限流",
    "err_auth": "key 无效或无权访问该接口（检查 .deepl-key 与 host 设置）",
    "err_bad_request": "请求参数被拒绝：{msg}",
    "err_too_large": "文本过大（单请求上限 128 KiB），请分段翻译",
    "err_http": "HTTP {status}：{msg}",
    "err_unknown": "未知错误",
    "err_network": "网络错误（检查网络/代理，DeepL API 可能需代理访问）：{e}",
}

STRINGS_EN = {
    # ---- main window
    "status_ready": "Ready",
    "app_ready_hint": "Ready — move away to snap into the edge pill, hover to expand; Ctrl+Enter translates",
    "app_ready_nokey": "No API key yet: click 「设」 in the title bar and paste your DeepL key",
    "btn_translate": "Translate",
    "btn_translating": "Translating…",
    "btn_clear": "Clear",
    "btn_copy_all": "Copy all",
    "add_lang": "＋ Add",
    "card_pending": "Pending",
    "card_cached": "cache hit · no cost",
    "card_chars": "{n} chars",
    "card_failed": "Failed",
    "card_quota_out": "quota exhausted",
    "card_paused": "Paused (not translated)",
    "status_all_paused": "All targets paused — click ▶ on a card to resume",
    "done": "Done",
    "status_copied": "Copied to clipboard",
    "status_translating_progress": "Translating {i}/{n}…",
    "status_langs_refreshed": "Language list refreshed: {n} languages",
    "status_langs_fetching": "Fetching language list…",
    "status_langs_need_key": "Set your key first to fetch the online language list",
    "status_langs_failed": "Fetch failed: {e}",
    "status_input_empty": "Enter text to translate first",
    "status_need_key": "No API key yet: paste your DeepL key in Settings",
    "status_need_target": "Pick at least one target language first",
    "status_settings_saved": "Settings saved",
    "status_ui_lang_switched": "Settings saved, UI language switched",
    "status_autostart_fail": "Saved, but writing autostart failed: {e}",
    "status_key_deleted": "Local key removed",
    "status_history_cleared": "History cleared",
    "status_cache_cleared": "Translation cache cleared",
    "usage_nokey": "no key",
    "hint_detected": "Detected: {lang}",
    "hint_cache_all": "All cached — this run costs nothing",
    "hint_estimate": "≈{total} chars will be used ({chars}×{langs})",
    # ---- settings dialog
    "dlg_settings": "Settings",
    "settings_key_hint": "Paste and click “Save” to replace the old key; “Delete key” removes it. The key is stored locally in .deepl-key only — never committed anywhere.",
    "host_auto": "Auto (by :fx suffix)",
    "host_free": "Free · api-free",
    "host_pro": "Pro · api.deepl.com",
    "sec_behavior": "Behavior",
    "sec_ui_lang": "UI language",
    "ui_auto": "Auto (follow system)",
    "chk_history": "Save history (history doubles as the cache log)",
    "chk_quality": "High-quality mode (next-gen model, quality first)",
    "chk_auto": "Auto-translate after typing pauses (1.5s debounce)",
    "chk_topmost": "Keep window on top",
    "chk_autostart": "Start with Windows (login shows the edge pill)",
    "chk_clear_cache": "Clear translation cache on restart (privacy)",
    "chk_clear_history": "Clear history on restart (privacy)",
    "chk_watchdog": "Keep-alive watchdog (auto-restart after unexpected death)",
    "wd_state_line": "Watchdog task: {state}",
    "wd_registered": "registered (checks every 30 min and after standby resume)",
    "wd_missing": "not registered",
    "wd_unknown": "query failed",
    "status_watchdog_fail": "Saved, but writing the watchdog task failed: {e}",
    "btn_save": "Save",
    "btn_delete_key": "Delete key",
    "btn_clear_history": "Clear history",
    "btn_clear_cache": "Clear cache",
    "btn_refresh_langs": "Refresh languages",
    "btn_close": "Close",
    "btn_ok": "OK",
    # ---- message boxes
    "mb_notice": "Notice",
    "mb_delete_key": "Remove the API key stored on this machine? (Your DeepL account is untouched; only the local .deepl-key file is deleted.)",
    "mb_clear_hist": "Clear all {n} history entries? (The translation cache is unaffected.)",
    "mb_clear_cache": "Clear the translation cache? (Cache hits save quota; after clearing, repeat translations are billed again.)",
    "mb_targets_max": "At most {n} pinned target languages (keeps the UI clean)",
    # ---- language picker
    "dlg_picker": "Choose pinned target languages",
    "lbl_search": "Search:",
    "lbl_selected": "Selected {n}/{max} (click a row to toggle)",
    # ---- history dialog
    "dlg_history": "History (last {n})",
    "hist_disabled": "History is currently off (enable it in Settings)",
    "hist_backfill": "Double-click an entry to refill the source text",
    # ---- key mask / usage / copy format
    "key_not_set": "not set",
    "key_set": "set (…{tail})",
    "usage_pct": "{c}/{l} ({p}%)",
    "copy_all_line": "[{name}] {text}",
    # ---- API error texts (classify_http_error / api_request)
    "err_quota": "Quota used up (monthly limit exhausted) — retry next month or upgrade your plan. This run has been stopped.",
    "err_overload": "DeepL overloaded / rate-limited",
    "err_auth": "Invalid key or no access to this endpoint (check .deepl-key and the host setting)",
    "err_bad_request": "Request rejected: {msg}",
    "err_too_large": "Text too large (128 KiB per request) — split it into parts",
    "err_http": "HTTP {status}: {msg}",
    "err_unknown": "unknown error",
    "err_network": "Network error (check network/proxy; the DeepL API may require a proxy): {e}",
}

_STRINGS = {"zh": STRINGS_ZH, "en": STRINGS_EN}
_UI_LANG = "zh"                       # 运行期界面语言；App 启动时按 config + 系统解析（smoke 恒为 zh）


def set_ui_lang(lang):
    global _UI_LANG
    _UI_LANG = lang if lang in _STRINGS else "zh"


def tr(key, **kw):
    """取界面文案：当前语言缺键回退中文，再缺回退 key 本身（键位齐全由 smoke 强制）。"""
    s = _STRINGS.get(_UI_LANG, {}).get(key) or STRINGS_ZH.get(key) or key
    return s.format(**kw) if kw else s


def _locale_to_lang(name):
    """locale 名 → zh / en / None（非 zh 开头一律 en；空名 None）。纯函数便于离线测试。"""
    n = (name or "").lower()
    return "zh" if n.startswith("zh") else ("en" if n else None)


def detect_ui_lang():
    """Windows 系统 UI 语言 → zh / en。探测失败兜底 zh（v0.2 前的唯一语言）。"""
    try:
        buf = ctypes.create_unicode_buffer(85)
        if ctypes.windll.kernel32.GetUserDefaultLocaleName(buf, 85):
            return _locale_to_lang(buf.value) or "zh"
    except Exception:
        pass
    return "zh"


def resolve_ui_lang(mode, detected=None):
    """config 偏好 > 系统探测。detected 供 smoke 显式注入做纯函数测试。"""
    if mode in _STRINGS:
        return mode
    return detected if detected in _STRINGS else detect_ui_lang()


# ---------------------------------------------------------------- 数据层

def _dbg(msg):
    """临时调试开关：DQ_DEBUG=1 时把药丸决策写入临时日志（诊断后移除）。"""
    if os.environ.get("DQ_DEBUG"):
        try:
            with open(r"C:\Users\Henry\AppData\Local\Temp\dq_poll.log", "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        except OSError:
            pass


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        try:
            os.replace(path, path + ".corrupt")
        except OSError:
            pass
        return json.loads(json.dumps(default))
    return d


def _replace_with_retry(src, dst, tries=3, wait=0.05):
    """os.replace 带短暂重试：Windows 上杀软/索引器瞬时占用目标文件会报 PermissionError，
    放弃即等于这次保存丢失（P-021）。占用持续到用尽次数则原样抛出。"""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(wait)


def save_json(path, data):
    """原子写（P-021）：先写同目录临时件再替换。直接 open(path,"w") 会先清空原文件，
    写到一半被注销/硬杀打断就留下半截 JSON——load_json 解析失败会把整份当损坏件弃用。"""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        _replace_with_retry(tmp, path)
    except OSError:
        pass
    finally:
        try:
            os.remove(tmp)            # 成功时临时件已被替换走；失败时清掉半截件
        except OSError:
            pass


def load_config():
    d = load_json(CONFIG_FILE, {})
    for k, v in DEFAULT_CONFIG.items():
        d.setdefault(k, json.loads(json.dumps(v)))
    return d


def load_cache():
    d = load_json(CACHE_FILE, {})
    return d if isinstance(d, dict) else {}


def load_history():
    d = load_json(HISTORY_FILE, [])
    return d if isinstance(d, list) else []


def append_history(history, entry):
    history.append(entry)
    if len(history) > HISTORY_MAX:
        del history[: len(history) - HISTORY_MAX]


def cache_key(text, target, model_type):
    h = hashlib.sha256()
    h.update(text.encode("utf-8"))
    for part in ("\x00", target, "\x00", model_type or ""):
        h.update(part.encode("utf-8"))
    return h.hexdigest()


def cache_prune(cache, limit=CACHE_MAX):
    if len(cache) <= limit:
        return cache
    items = sorted(cache.items(), key=lambda kv: kv[1].get("ts", 0), reverse=True)
    return dict(items[:limit])


def load_key():
    try:
        with open(KEY_FILE, encoding="utf-8") as f:
            k = f.read().strip()
        return k or None
    except OSError:
        return None


def save_key(key):
    try:
        if key:
            with open(KEY_FILE, "w", encoding="utf-8") as f:
                f.write(key.strip() + "\n")
        elif os.path.exists(KEY_FILE):
            os.remove(KEY_FILE)
    except OSError:
        pass


def key_masked(key):
    if not key:
        return tr("key_not_set")
    tail = key[-4:] if len(key) >= 4 else key
    return tr("key_set", tail=tail)


# ---------------------------------------------------------------- 开机自启（U-004 拍板方案 A：注册表 HKCU Run 键）

def _autostart_cmd():
    """自启命令。优先 pythonw.exe 免登录闪控制台；--minimized 使自启直接呈药丸态
    （手动双击不带此参数、仍开完整窗）；预留 PyInstaller 打包分支（sys.frozen 时 exe 即一切）。"""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.basename(exe).lower() != "pythonw.exe" and os.path.exists(pyw):
        exe = pyw
    return f'"{exe}" "{os.path.abspath(sys.argv[0])}" --minimized'


def autostart_enabled(key_path=RUN_KEY_PATH):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as k:
            winreg.QueryValueEx(k, AUTOSTART_NAME)
        return True
    except OSError:
        return False


def autostart_enable(key_path=RUN_KEY_PATH):
    """upsert：键不存在则建；文件移动后重新保存一次设置即自愈。"""
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as k:
        winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, _autostart_cmd())


def autostart_disable(key_path=RUN_KEY_PATH):
    """幂等：键或值不存在时静默成功。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, AUTOSTART_NAME)
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------- 看门狗保活（U-007：OS 调度短命检查进程）
# 两份死亡证据（2026-11-15/11-17 尸检）都指向「待机转换窗口内被外部硬杀」——
# 防死做不到（TerminateProcess 不给进程反应机会），只能死后快速复活。看门狗不设
# 常驻进程：计划任务每次触发临时起一个 --watchdog-check 实例，判活→读取证日志→
# 该拉就拉→即退（秒级）。自身保活交给 OS 调度——检查进程被杀也无所谓，调度权在
# Windows 手里，下个周期照常再跑，「谁看门看门狗」的递归在 OS 层终结。

# 待机唤醒事件（Kernel-Power 507=退出连接待机）触发器；Subscription 内嵌 XML 须转义
WD_EVENT_QUERY = "*[System[Provider[@Name='Microsoft-Windows-Kernel-Power'] and (EventID=507)]]"
WD_SUBSCRIPTION_ESCAPED = (
    '&lt;QueryList&gt;&lt;Query Id="0" Path="System"&gt;'
    '&lt;Select Path="System"&gt;' + WD_EVENT_QUERY + '&lt;/Select&gt;&lt;/Query&gt;&lt;/QueryList&gt;'
)


def _watchdog_paths():
    """(exe, script)：pythonw 优先（免控制台闪现）；frozen 打包时 exe 即一切、script 为空。
    脚本路径取 __file__ 而非 sys.argv[0]——E2E 实测教训（U-007）：从任何导入方（探针/宿主
    进程）调用注册时 argv[0] 是调用方路径，任务动作会指错目标。"""
    if getattr(sys, "frozen", False):
        return sys.executable, ""
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.basename(exe).lower() != "pythonw.exe" and os.path.exists(pyw):
        exe = pyw
    return exe, os.path.abspath(__file__)


def _watchdog_cmd():
    exe, script = _watchdog_paths()
    if script:
        return f'"{exe}" "{script}" --watchdog-check'
    return f'"{exe}" --watchdog-check'


def _watchdog_task_xml(start=None, arm_triggers=True):
    """计划任务定义 XML（现拼免外部文件）。
    触发器=每 30 分钟周期兜底 + 待机唤醒事件（507）即时检查；登录场景由既有 HKCU
    Run 自启承担（双触发会在登录瞬间三实例竞态——U-007 拍板不重复注册）。
    arm_triggers=False 仅供 smoke 的 roundtrip 用：只验注册/查询/注销链路，不武装
    真实触发器，保证自检零副作用（不拉活、不占调度）。"""
    exe, script = _watchdog_paths()
    args = f'"{script}" --watchdog-check' if script else "--watchdog-check"
    start = start or datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    triggers = ""
    if arm_triggers:
        triggers = f'''    <TimeTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>PT{WATCHDOG_INTERVAL_MIN}M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </TimeTrigger>
    <EventTrigger>
      <Enabled>true</Enabled>
      <Subscription>{WD_SUBSCRIPTION_ESCAPED}</Subscription>
    </EventTrigger>
'''
    return f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>deepl-quick watchdog: revive after silent process death; skips revive when the last exit was clean (user closed)</Description>
    <URI>/deepl-quick/watchdog</URI>
  </RegistrationInfo>
  <Triggers>
{triggers}  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT2M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{exe}</Command>
      <Arguments>{args}</Arguments>
    </Exec>
  </Actions>
</Task>
'''


def _schtasks(args):
    """schtasks 子进程封装：失败抛 RuntimeError（rc+输出摘要）。输出仅进错误信息，不进 UI
    正常路径；解码用 mbcs（schtasks 输出走控制台 ANSI 代码页——账本「两端编码都要显式」同族）。"""
    try:
        p = subprocess.run(["schtasks"] + args, capture_output=True)
    except OSError as e:
        raise RuntimeError(f"schtasks spawn failed: {e}")
    if p.returncode != 0:
        detail = (p.stderr or b"").strip() or (p.stdout or b"").strip()
        raise RuntimeError(f"schtasks {' '.join(args)} exit {p.returncode}: "
                           f"{detail.decode('mbcs', errors='replace')[:200]}")


def watchdog_task_registered(task_name=WATCHDOG_TASK_NAME):
    try:
        _schtasks(["/query", "/tn", task_name])
        return True
    except RuntimeError:
        return False


def watchdog_task_enable(task_name=WATCHDOG_TASK_NAME, arm_triggers=True):
    """upsert：XML 落临时文件（UTF-16 带 BOM，schtasks 要求）→ /f 覆盖注册（幂等）。
    动作指向当前 pythonw+脚本，仓库移动后重存一次设置即自愈（同自启 upsert 语义）。"""
    xml = _watchdog_task_xml(arm_triggers=arm_triggers)
    fd, tmp = tempfile.mkstemp(suffix=".xml")
    try:
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(xml)
        _schtasks(["/create", "/f", "/tn", task_name, "/xml", tmp])
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def watchdog_task_disable(task_name=WATCHDOG_TASK_NAME):
    """幂等：任务不存在时静默成功（空目录 \\deepl-quick 残留无害，任务计划程序里可见）。"""
    try:
        _schtasks(["/delete", "/f", "/tn", task_name])
    except RuntimeError:
        pass


def _log_tail_app_line(path=None):
    """取证日志末条「应用写的行」（wd-check 审计行不是状态，跳过）；无日志/全空 → None。
    path=None 延迟到调用时解析 CRASH_LOG——默认参数会在模块加载时绑死原路径，
    smoke 的临时目录重定向就失效了（自检纪律）。"""
    if path is None:
        path = CRASH_LOG
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
    except OSError:
        return None
    for ln in reversed(lines):
        if "wd-check" not in ln:
            return ln
    return None


def wd_should_revive(tail):
    """纯函数：末条应用行决定复活意图。exit: clean = 用户主动 ✕，尊重不拉活；
    其余（startup / startup (revived) / FATAL / exit: mutex / 无日志）= 他杀或未知，拉活。"""
    if not tail:
        return True
    return "exit: clean" not in tail


def _instance_alive(name=SINGLE_INSTANCE_MUTEX):
    """试创互斥判活：ERROR_ALREADY_EXISTS=183 → 有活实例。成功=无实例（句柄立即关闭，
    让位给随后复活的实例）。fail-closed：句柄拿不到当「活着」，绝不误拉。"""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        return True
    alive = ctypes.get_last_error() == 183
    k32.CloseHandle(handle)
    return alive


def _watchdog_revive():
    """拉活。CREATE_BREAKAWAY_FROM_JOB 优先：计划任务给实例配作业对象，分离后复活体
    不随任务收尾连坐；作业拒绝分离（ACCESS_DENIED）时退回普通 Popen（任务正常完成
    本就不杀子进程，实测为准，见 U-007 验收）。pythonw 无窗口，两秒后父进程即退。"""
    exe, script = _watchdog_paths()
    cmd = [exe, "--minimized", "--revived"] if not script else [exe, script, "--minimized", "--revived"]
    try:
        subprocess.Popen(cmd, creationflags=subprocess.CREATE_BREAKAWAY_FROM_JOB)
    except OSError:
        subprocess.Popen(cmd)


def run_watchdog_check():
    """看门狗短命模式：由计划任务触发，判活 → 读取证日志末行 → 该拉就拉 → 即退。
    注意本进程不写普通 startup 行（会污染末行判据），只写 wd-check 审计行。"""
    if _instance_alive():
        return 0
    tail = _log_tail_app_line()
    if not wd_should_revive(tail):
        _crashlog("wd-check: skip (user closed)")
        return 0
    _crashlog(f"wd-check: revive (tail={tail})")
    _watchdog_revive()
    return 0


# topmost 真实样式位检测（U-006 补记盲区修复）：Tk 的 wm_attributes("-topmost")
# 返回内部缓存，外部程序经 Win32 SetWindowPos 直接降级后仍报 True，纯 Tk 检测
# 永不触发重申——必须问系统本人。argtypes 显式声明：不设时句柄/负值常量按
# c_int 零扩展的 ctypes 坑（账本在册）。
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_u32.GetAncestor.argtypes = (ctypes.c_void_p, ctypes.c_uint)
_u32.GetAncestor.restype = ctypes.c_void_p
_u32.GetWindowLongW.argtypes = (ctypes.c_void_p, ctypes.c_int)
_u32.GetWindowLongW.restype = ctypes.c_long
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
GA_ROOT = 2


def _is_real_topmost(hwnd):
    """读 Windows 真实样式位判断 topmost。winfo_id 在 Tk 窗口上可能是内部子窗
    句柄，先 GetAncestor(GA_ROOT) 上到真顶层再查 EXSTYLE。"""
    try:
        hwnd = int(hwnd)
    except (TypeError, ValueError):
        return False
    if not hwnd:
        return False
    try:
        root_hwnd = _u32.GetAncestor(hwnd, GA_ROOT) or hwnd
        ex = _u32.GetWindowLongW(root_hwnd, GWL_EXSTYLE)
        return bool(ex & WS_EX_TOPMOST)
    except Exception:
        return False


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


_u32.WindowFromPoint.argtypes = (_POINT,)
_u32.WindowFromPoint.restype = ctypes.c_void_p


def _lost_topmost_band(hwnd, x, y, w, h):
    """U-008 盲区检测：位=1 但真实带序已掉（bit-on/band-off）——窗中心
    WindowFromPoint 命中的根窗口不是自己、且命中者不带 WS_EX_TOPMOST 位，即被
    普通带窗口盖住。位读取（_is_real_topmost）看不见该状态：系统对非 topmost
    带窗口的 SetWindowLong 写位静默过滤，位可在带已丢时残留为 1（2026-11-18
    EnumWindows 序位 + WindowFromPoint + 抓屏三证在案）。命中 topmost 带邻居
    不视为丢失——带内邻居不争顶。"""
    try:
        hwnd = int(hwnd)
    except (TypeError, ValueError):
        return False
    if not hwnd:
        return False
    try:
        root_hwnd = _u32.GetAncestor(hwnd, GA_ROOT) or hwnd
        hit = _u32.WindowFromPoint(_POINT(int(x) + int(w) // 2, int(y) + int(h) // 2))
        if not hit:
            return False
        hit_root = _u32.GetAncestor(hit, GA_ROOT) or hit
        if hit_root == root_hwnd:
            return False
        ex = _u32.GetWindowLongW(hit_root, GWL_EXSTYLE)
        return not (ex & WS_EX_TOPMOST)
    except Exception:
        return False


def active_targets(targets, paused):
    """P-020：参与本次翻译的目标语＝常驻清单去掉临时停用（会话级集合）。"""
    return [t for t in targets if t not in paused]


def card_height_for(displaylines):
    """P-019：卡片译文框高度＝真实折行数（下限 2 行，保持既有空卡观感）。"""
    return max(2, int(displaylines or 0))


def acquire_single_instance(name=SINGLE_INSTANCE_MUTEX):
    """防双开：自启药丸常驻时再手动双击，右缘会叠出两枚胶囊。成功分支的互斥句柄
    刻意随进程存活不关闭；互斥创建失败宁可放行也不拦启动（fail-open）。"""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        return True
    if ctypes.get_last_error() == 183:       # ERROR_ALREADY_EXISTS
        k32.CloseHandle(handle)
        return False
    return True


def pick_host(key, mode="auto", override=""):
    """选 API host：override > 显式模式 > 按 :fx 后缀自动判断。"""
    if override:
        return override.rstrip("/")
    if mode == "free":
        return HOST_FREE
    if mode == "pro":
        return HOST_PRO
    return HOST_FREE if (key or "").endswith(":fx") else HOST_PRO


def lang_name(code):
    return LANG_NAMES.get(code) or LANG_NAMES.get((code or "").split("-")[0]) or (code or "?")


def fmt_num(n):
    if n >= 10**6:
        return f"{n / 10**6:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def fmt_usage(count, limit):
    if limit <= 0 or limit >= 10**11:      # 未设上限/成本控制时
        return f"{fmt_num(count)} / ∞"
    return tr("usage_pct", c=fmt_num(count), l=fmt_num(limit), p=count * 100 // max(limit, 1))


def format_copy_all(results):
    """results: [(code, text)] → 复制全部的统一格式"""
    return "\n".join(tr("copy_all_line", name=lang_name(c), text=t) for c, t in results if t)


# ---------------------------------------------------------------- API 层

class ApiError(Exception):
    def __init__(self, message, status=None, trace_id=None):
        super().__init__(message)
        self.status = status
        self.trace_id = trace_id


class QuotaError(ApiError):
    pass                                    # 456 额度耗尽，绝不重试


class BadRequest(ApiError):
    pass                                    # 400 参数错，不重试


class AuthError(ApiError):
    pass                                    # 401/403 key 无效


class NetworkError(ApiError):
    pass                                    # 超时/连接失败


def classify_http_error(status, body=""):
    """HTTP 状态码 → (异常类, 本地化提示)。纯函数，便于离线测试。"""
    msg = ""
    try:
        msg = (json.loads(body) or {}).get("message", "") or (body or "")[:200]
    except Exception:
        msg = (body or "")[:200]
    if status == 456:
        return QuotaError, tr("err_quota")
    if status in (429, 529):
        return ApiError, tr("err_overload")
    if status in (401, 403):
        return AuthError, tr("err_auth")
    if status == 400:
        return BadRequest, tr("err_bad_request", msg=msg or tr("err_unknown"))
    if status == 413:
        return BadRequest, tr("err_too_large")
    return ApiError, tr("err_http", status=status, msg=msg or tr("err_unknown"))


def build_url(host, path):
    return host.rstrip("/") + path


def api_request(key, host, method, path, payload=None):
    """单次 HTTP 请求（不含重试）。urllib 遵循 https_proxy 等环境变量代理。"""
    data = None
    headers = {"Authorization": "DeepL-Auth-Key " + (key or "")}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(build_url(host, path), data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        trace = e.headers.get("X-Trace-ID") if e.headers else None
        cls, msg = classify_http_error(e.code, body)
        raise cls(msg, status=e.code, trace_id=trace) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise NetworkError(tr("err_network", e=e)) from None


def translate_text(key, host, text, target, model_type=None, request_fn=api_request):
    """翻译一段文本。429/529 按退避重试，其余错误直接抛出。"""
    payload = {"text": [text], "target_lang": target, "show_billed_characters": True}
    if model_type:
        payload["model_type"] = model_type
    last = None
    for delay in (None,) + RETRY_DELAYS:
        if delay:
            time.sleep(delay)
        try:
            resp = request_fn(key, host, "POST", "/v2/translate", payload)
            return resp["translations"][0]
        except ApiError as e:
            if e.status in (429, 529):
                last = e
                continue
            raise
    raise last


def fetch_usage(key, host, request_fn=api_request):
    resp = request_fn(key, host, "GET", "/v2/usage")
    return resp.get("character_count", 0), resp.get("character_limit", 0)


def fetch_target_languages(key, host, request_fn=api_request):
    """动态目标语清单。/v3/languages 防御性解析（正式 schema 待 U-002 实测），
    失败回退 /v2/languages?type=target（deprecated 但格式稳定）。返回 [(code, name, supports_formality)]。"""
    try:
        resp = request_fn(key, host, "GET", "/v3/languages")
        items = resp if isinstance(resp, list) else resp.get("languages", [])
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            code = item.get("language") or item.get("code")
            if not code:
                continue
            sup = item.get("supported_as") or {}
            if isinstance(sup, dict) and sup:
                tr = sup.get("translate") or {}
                if tr and tr.get("target") is False:
                    continue
            out.append((code, item.get("name") or code, bool(item.get("supports_formality"))))
        if out:
            return out
    except ApiError:
        pass
    resp = request_fn(key, host, "GET", "/v2/languages?type=target")
    return [(i["language"], i.get("name", i["language"]), bool(i.get("supports_formality")))
            for i in resp if isinstance(i, dict) and i.get("language")]


# ---------------------------------------------------------------- UI 部件

class ScrollFrame(tk.Frame):
    """Canvas + 内嵌 Frame 的可滚动容器（卡片列表 / 语言选择器共用）。"""

    def __init__(self, master, bg=BG, **kw):
        super().__init__(master, bg=bg, **kw)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0)
        self.sb = tk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.sb.set)
        self.sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.refresh())
        self.canvas.bind("<Configure>",
                         lambda e: self.canvas.itemconfigure(self._win, width=e.width))
        self.canvas.bind("<Enter>", lambda e: self.canvas.bind_all("<MouseWheel>", self._wheel))
        self.canvas.bind("<Leave>", lambda e: self.canvas.unbind_all("<MouseWheel>"))

    def _wheel(self, e):
        self.canvas.yview_scroll(-1 if e.delta > 0 else 1, "units")

    def refresh(self):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))


# ---------------------------------------------------------------- 主应用

class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        set_ui_lang(resolve_ui_lang(self.cfg.get("ui_lang", "auto")))   # 先定语言再建 UI（U-005）
        self.root.report_callback_exception = self._report_cb_exc   # 回调异常落取证日志（U-006 A）
        self.key = load_key()
        # P-017 隐私开关：重启即清空（先于加载落地，崩溃死亡留下的残留同样被清）
        if self.cfg.get("clear_cache_on_exit"):
            save_cache_file({})
        if self.cfg.get("clear_history_on_exit"):
            save_history_file([])
        self.cache = load_cache()
        self.history = load_history()
        self.msgq = queue.Queue()
        self.cards = {}                  # target → {"frame","text","status","pause"}
        self._paused = set()             # P-020 临时停用的目标语（会话级，不落 config）
        self._langs_cache = None         # 动态语言清单 [(code,name,formality)]
        self._busy = False
        self._drag = None
        self._rs = None
        self._pressing = False          # 拖动/拉伸中暂停自动折叠
        self._pill_mode = False
        self._pill_y = max(0, int(self.cfg.get("pill_y", 120)))
        self._normal_size = (W, H)
        self._pill_w = 34
        self._leave_after = None        # 鼠标离开后的延迟折叠定时器
        self._pill_font = None
        self._still = (0, 0)            # 折叠瞬间的指针位置：静止点，防弹跳
        self._auto_after = None
        self._band_loss_logged = False  # U-008：带掉取证日志的每事件闩（健康即复位）
        self._last_usage_fetch = 0.0
        self._icon = None
        self._settings = None
        self._picker = None
        self._history_win = None

        self._build_ui()
        self._restore_window()
        self.root.attributes("-topmost", bool(self.cfg.get("topmost")))
        self.rebuild_cards()
        self.root.after(80, self._poll)
        self.root.after(400, self._auto_pill_poll)
        self._refresh_usage_async(force=True)
        self.set_status(tr("app_ready_hint") if self.key
                        else tr("app_ready_nokey"))
        self._watchdog_selfheal()

    def _watchdog_selfheal(self):
        """U-007 自愈一致性：config 开但任务不在（用户在任务计划程序手删/换机搬运）→
        静默补注册。只在勾过看门狗时才查（默认关 = 零子进程开销）；失败仅落取证日志，
        绝不影响主窗。"""
        if not self.cfg.get("watchdog_enabled"):
            return
        try:
            if not watchdog_task_registered():
                watchdog_task_enable()
                _crashlog("watchdog: task re-registered (self-heal)")
        except Exception as e:
            _crashlog(f"watchdog: self-heal failed: {e}")

    # ---- 窗口骨架

    def _make_icon(self):
        img = tk.PhotoImage(width=32, height=32)
        img.put("#0f2b46", to=(0, 0, 32, 32))
        img.put("#4fc3f7", to=(4, 6, 15, 17))
        img.put("#ffffff", to=(18, 13, 28, 23))
        self._icon = img
        self.root.iconphoto(True, img)

    def _build_ui(self):
        self.root.title(f"deepl-quick v{APP_VERSION}")
        self.root.configure(bg=BG)
        self.root.overrideredirect(True)     # 无边框：拖动/折叠/resize 全自绘
        self._make_icon()

        # 自绘标题栏：拖动 + 用量徽标 + 钉/设/史/—/✕
        tb = tk.Frame(self.root, bg=TITLE_BG)
        tb.pack(fill="x")
        self.lbl_title = tk.Label(tb, text=f" deepl-quick v{APP_VERSION}", bg=TITLE_BG, fg="white",
                                  font=(FONT, 9, "bold"))   # 9 号：给右缘按钮组留预算（P-018）
        for w in (self.lbl_title, tb):
            w.bind("<Button-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
            w.bind("<ButtonRelease-1>", self._drag_end)
        self.lbl_usage = tk.Label(tb, text="", bg=TITLE_BG, fg="#9fb3c8", font=(FONT, 8))
        self.lbl_usage.pack(side="right", padx=(0, 8))   # 最右：用量徽标
        self._title_btn(tb, "✕", self.quit_app)          # 之后依次向左：✕ — 史 设 钉
        self._title_btn(tb, "—", self._manual_collapse)
        self._title_btn(tb, "史", self.open_history)
        self._title_btn(tb, "设", self.open_settings)
        self.lbl_pin = self._title_btn(tb, "钉", self.toggle_topmost)
        self._update_pin()
        # 标题最后排入（P-018）：空间不足时被裁的是标题文本而非字形按钮——
        # v0.3.5 起版本串变宽＋用量徽标同框，「钉」曾被挤成 1px（mock 截图抓出）
        self.lbl_title.pack(side="left")

        # 输入区
        self.input = tk.Text(self.root, height=4, font=(FONT, 11), wrap="word", relief="flat",
                             highlightthickness=1, highlightbackground="#d0d4d8",
                             highlightcolor=TITLE_BG, bg="white", fg="#333333",
                             insertbackground="#333333", undo=True)
        self.input.pack(fill="x", padx=12, pady=(10, 0))
        self.input.bind("<Control-Return>", self._on_ctrl_enter)
        self.input.bind("<KeyRelease>", self._on_input_key)

        # 操作行
        bar = tk.Frame(self.root, bg=BG)
        bar.pack(fill="x", padx=12, pady=6)
        self.btn_go = self._bar_btn(bar, tr("btn_translate"), self.translate_all, primary=True)
        self.btn_clear = self._bar_btn(bar, tr("btn_clear"), self.clear_input)
        self.btn_copy_all = self._bar_btn(bar, tr("btn_copy_all"), self.copy_all)
        # ＋语言并入按钮行（用户拍板：提高纵向空间利用率，省出整行给结果卡片）；
        # 行内不再放提示文本——检测/估算提示移到状态栏（P-018：DPIAware 下行宽曾超支 80px）
        self.lbl_add = self._bar_btn(bar, tr("add_lang"), self.open_picker)

        # 状态栏 + 右下角 resize 手柄——先于滚动区 pack（P-018）：side=bottom 先占住底部，
        # 否则 scroll（expand=True）先吃光腔体、卡片一多状态栏就被挤成 0 高（素材摆拍抓出）
        statusbar = tk.Frame(self.root, bg=BG)
        statusbar.pack(fill="x", side="bottom")
        self.lbl_status = tk.Label(statusbar, text=tr("status_ready"), bg=BG, fg="#8a94a0",
                                   font=(FONT, 9), anchor="w")
        self.lbl_status.pack(side="left", fill="x", expand=True, padx=(12, 0), pady=(2, 6))
        grip = tk.Label(statusbar, text="◢", bg=BG, fg="#b0b6bd", font=(FONT, 10),
                        cursor="size_nw_se")
        grip.pack(side="right", padx=(0, 4))
        grip.bind("<Button-1>", self._resize_start)
        grip.bind("<B1-Motion>", self._resize_move)
        grip.bind("<ButtonRelease-1>", self._drag_end)

        # 结果卡片容器（可滚动）——吃状态栏之外的余量
        self.scroll = ScrollFrame(self.root)
        self.scroll.pack(fill="both", expand=True, padx=12, pady=(6, 0))

        # 贴边药丸形态：主内容收起后只剩一枚「译」小胶囊，贴屏幕右缘
        self.pill = tk.Frame(self.root, bg=TITLE_BG, cursor="hand2")
        self.lbl_pill = tk.Label(self.pill, text="译", bg=TITLE_BG, fg="white",
                                 font=(FONT, 11, "bold"), cursor="hand2")
        self.lbl_pill_usage = tk.Label(self.pill, text="", bg=TITLE_BG, fg="#f39c12",
                                       font=(FONT, 8, "bold"), cursor="hand2")
        self.lbl_pill.pack(side="left", padx=(8, 0), pady=4)
        self.lbl_pill_usage.pack(side="left", padx=(4, 8))
        self._pill_font = tkfont.Font(root=self.root, family=FONT, size=11, weight="bold")
        for w in (self.pill, self.lbl_pill, self.lbl_pill_usage):
            w.bind("<Motion>", self._pill_motion)   # 只认真实移动事件：静止指针不误弹（P-003）
        self._pack_specs = [
            (tb, {"fill": "x"}),
            (self.input, {"fill": "x", "padx": 12, "pady": (10, 0)}),
            (bar, {"fill": "x", "padx": 12, "pady": 6}),
            (statusbar, {"fill": "x", "side": "bottom"}),   # 先于 scroll：同 _build_ui 的占底语义（P-018）
            (self.scroll, {"fill": "both", "expand": True, "padx": 12, "pady": (6, 0)}),
        ]

    def _title_btn(self, bar, text, cmd):
        lbl = tk.Label(bar, text=text, bg=TITLE_BG, fg="#c8d0d8", font=(FONT, 10),
                       padx=8, cursor="hand2")
        lbl.pack(side="right")
        lbl.bind("<Button-1>", lambda e: cmd())
        return lbl

    def _bar_btn(self, bar, text, cmd, primary=False):
        lbl = tk.Label(bar, text=text, bg=TITLE_BG if primary else "#e4e6e9",
                       fg="white" if primary else "#333333", font=(FONT, 10),
                       padx=10, pady=3, cursor="hand2")   # padx 10：行宽预算（P-018，en 下曾超支 80px）
        lbl.pack(side="left", padx=(0, 8))
        lbl.bind("<Button-1>", lambda e: cmd())
        return lbl

    def _restore_window(self):
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        geo = self.cfg.get("window") or {}
        x = max(-20, min(int(geo.get("x", sw - W - 60)), sw - 120))
        y = max(-20, min(int(geo.get("y", 80)), sh - 120))
        w = max(420, min(int(geo.get("w", W)), sw - x))
        h = max(480, min(int(geo.get("h", H)), sh - y))
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _drag_start(self, e):
        self._drag = (e.x, e.y)
        self._pressing = True

    def _drag_move(self, e):
        if self._drag:
            x = self.root.winfo_x() + e.x - self._drag[0]
            y = self.root.winfo_y() + e.y - self._drag[1]
            self.root.geometry(f"+{x}+{y}")

    def _resize_start(self, e):
        self._rs = (self.root.winfo_width(), self.root.winfo_height())
        self._pressing = True

    def _resize_move(self, e):
        if self._rs:
            w = max(420, self._rs[0] + e.x - 12)
            h = max(480, self._rs[1] + e.y - 4)
            self.root.geometry(f"{w}x{h}")

    def _drag_end(self, _e=None):
        self._pressing = False
        self._store_geometry()               # P-021：拖动/拉伸一松手就落盘（二者共用本处理）
        save_config_file(self.cfg)

    # ---- 贴边药丸（离开 0.75s 自动折叠、悬停展开、静止不弹跳、拖动/弹窗不折叠）

    def _dialogs_open(self):
        for w in (self._settings, self._picker, self._history_win):
            if w is not None and w.winfo_exists():
                return True
        return False

    def _pointer_inside(self):
        x, y = self.root.winfo_pointerx(), self.root.winfo_pointery()
        wx, wy = self.root.winfo_x(), self.root.winfo_y()
        return (wx <= x <= wx + self.root.winfo_width()
                and wy <= y <= wy + self.root.winfo_height())

    def _pill_w_now(self):
        text = "译"
        badge = self.lbl_pill_usage.cget("text")
        if badge:
            text += " " + badge
        return self._pill_font.measure(text) + 24

    def _enter_pill(self, force=False):
        _dbg(f"enter_pill force={force} inside={self._pointer_inside()} mode={self._pill_mode}")
        if self._pill_mode:
            return
        if not force and self._pointer_inside():     # 指针在窗内绝不折叠（防弹跳）
            return
        sh = self.root.winfo_screenheight()
        w, h = self.root.winfo_width(), self.root.winfo_height()
        self._normal_size = (max(w, 420), max(h, 480))
        self._pill_y = max(0, min(self.root.winfo_y(), sh - PILL_H))
        self._pill_w = self._pill_w_now()
        for widget, opts in self._pack_specs:
            widget.pack_forget()
        self.pill.pack(fill="both", expand=True)
        sw = self.root.winfo_screenwidth()
        self.root.geometry(f"{self._pill_w}x{PILL_H}+{sw - self._pill_w}+{self._pill_y}")
        self._pill_mode = True
        self._still = (self.root.winfo_pointerx(), self.root.winfo_pointery())

    def _exit_pill(self):
        _dbg("exit_pill called")
        if not self._pill_mode:
            return
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = self._normal_size
        x = max(0, sw - w)                   # 展开位固定贴右缘、顶部对齐药丸
        y = max(0, min(self._pill_y, sh - h))
        self.pill.pack_forget()
        for widget, opts in self._pack_specs:
            widget.pack(**opts)
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self._pill_mode = False
        _dbg(f"exit_pill done -> {w}x{h}+{x}+{y} pointer=({self.root.winfo_pointerx()},{self.root.winfo_pointery()})")
        self.scroll.refresh()

    def _manual_collapse(self):
        self._enter_pill(force=True)

    def _report_cb_exc(self, exc, val, tb):
        """Tk 回调异常取证（原默认行为是 print 到 pythonw 的 None stderr＝静默吞掉）。"""
        _crashlog("callback exception: " + "".join(traceback.format_exception(exc, val, tb)))

    def _poll_selfheal(self):
        """U-006 方案 B：分辨率变化自愈（越界夹回主屏）＋ topmost 重申。
        只在实际越界/丢置顶时动作，避免每 150ms 扰动几何；拖动/拉伸中不干预。
        弹窗打开期间整体跳过（P-016）：重申 topmost 会把主窗重新插到 topmost 带
        顶端，压住属主关系在它之上的设置/历史/选语言弹窗。
        U-008 补带序盲区：位=1 但真实带序已掉（bit-on/band-off）时位读取看不见，
        以窗中心自命中检测兜底；Tk attributes(True) 每次重发 SetWindowPos（P-016
        副作用即证），位已置也能插回 topmost 带顶。"""
        if self._pressing or self._dialogs_open():
            return
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = self.root.winfo_width(), self.root.winfo_height()
        x, y = self.root.winfo_x(), self.root.winfo_y()
        if x < 0 or y < 0 or x + w > sw or y + h > sh:
            nx, ny = _clamp_xy(x, y, w, h, sw, sh)
            # 必须全串（带尺寸）：实测全串 geometry 请求后紧跟的 position-only 串
            # 会被 Tk 静默吞掉（首次不发效，下一轮才生效）——全串首 call 即落地
            self.root.geometry(f"{w}x{h}+{nx}+{ny}")
            if self._pill_mode:
                self._pill_y = ny
        if self.cfg.get("topmost"):
            try:
                hwnd = self.root.winfo_id()
                # 读真实样式位而非 wm_attributes：外部 SetWindowPos 降级后 Tk 缓存仍报 True
                # （U-006 补记盲区），纯 Tk 检测在真实降级场景下永不重申
                if not _is_real_topmost(hwnd):
                    self.root.attributes("-topmost", True)
                elif _lost_topmost_band(hwnd, self.root.winfo_rootx(), self.root.winfo_rooty(),
                                        self.root.winfo_width(), self.root.winfo_height()):
                    # 位在带掉（U-008）：只发生在系统级转换（RDP 重连/睡眠唤醒/全屏
                    # 切换类），公开 API 无法伪造（SetWindowLong 写位被系统过滤）；
                    # 落一条取证日志（每事件闩，防洪）供下次复发归因。
                    if not self._band_loss_logged:
                        _crashlog("topmost band-loss detected (bit set, buried) -> re-assert")
                        self._band_loss_logged = True
                    self.root.attributes("-topmost", True)
                else:
                    self._band_loss_logged = False
            except tk.TclError:
                pass

    def _auto_pill_poll(self):
        self._poll_selfheal()
        if self._pill_mode:
            # 展开靠轮询指针坐标（winfo_pointer 按需读真实位置，不依赖事件投递，
            # RDP/虚拟化下 Motion 事件可能整批丢失——P-007 实测）；静止点不弹（P-003）
            px, py = self.root.winfo_pointerx(), self.root.winfo_pointery()
            inside = self._pointer_inside()
            _dbg(f"poll pill px={px} py={py} inside={inside} still={self._still} "
                 f"wx={self.root.winfo_x()} wy={self.root.winfo_y()} "
                 f"ww={self.root.winfo_width()} wh={self.root.winfo_height()}")
            if inside and (px, py) != self._still:
                self._exit_pill()
        else:
            inside = self._pointer_inside()
            _dbg(f"poll main px={self.root.winfo_pointerx()} "
                 f"py={self.root.winfo_pointery()} inside={inside} pressing={self._pressing} "
                 f"ww={self.root.winfo_width()} wh={self.root.winfo_height()}")
            if (not self._pressing and not self._dialogs_open() and not inside):
                if self._leave_after is None:
                    _dbg("schedule collapse in 750ms")
                    self._leave_after = self.root.after(750, self._do_collapse)
            elif self._leave_after is not None:
                self.root.after_cancel(self._leave_after)
                self._leave_after = None
                _dbg("cancel collapse (pointer back)")
        self.root.after(150, self._auto_pill_poll)

    def _do_collapse(self):
        self._leave_after = None
        _dbg("do_collapse fired")
        if (not self._pill_mode and not self._pressing and not self._dialogs_open()
                and not self._pointer_inside()):
            self._enter_pill()

    def _pill_motion(self, _e):
        """快速路径：真实移动事件到达时立即展开（轮询兜底见 _auto_pill_poll）。"""
        px, py = self.root.winfo_pointerx(), self.root.winfo_pointery()
        _dbg(f"pill_motion px={px} py={py} still={self._still} pressing={self._pressing}")
        if self._pill_mode and not self._pressing and (px, py) != self._still:
            self._exit_pill()

    # ---- 结果卡片

    def rebuild_cards(self):
        for c in self.cards.values():
            c["frame"].destroy()
        self.cards.clear()
        for t in self.cfg["targets"]:
            paused = t in self._paused
            f = tk.Frame(self.scroll.inner, bg=CARD_BG)
            f.pack(fill="x", pady=3)
            head = tk.Frame(f, bg=CARD_BG)
            head.pack(fill="x")
            tk.Label(head, text=f"{lang_name(t)}  {t}", bg=CARD_BG,
                     fg="#999999" if paused else "#444444",
                     font=(FONT, 9, "bold")).pack(side="left", padx=(8, 0), pady=(4, 0))
            st = tk.Label(head, text=tr("card_paused") if paused else tr("card_pending"),
                          bg=CARD_BG, fg="#999999", font=(FONT, 8))
            st.pack(side="left", padx=8)
            # 头部右缘图标组：「×」移除该目标语（P-015 拍板）／「⏸/▶」临时停用（P-020 拍板）／复制 ⧉。
            # pack side=right 先 pack 的在最右：代码序 ×、⏸、⧉ ＝ 视觉 ⧉ ⏸ ×。
            # 图标字形雅黑没有，显式用 Segoe UI Symbol（Tk 无字体回退）。
            rm = tk.Label(head, text="×", bg="#ffffff", fg="#b05252", font=(FONT, 10, "bold"),
                          relief="raised", borderwidth=1, padx=6, pady=2, cursor="hand2")
            rm.pack(side="right", padx=(0, 8), pady=(4, 0))
            rm.bind("<Button-1>", lambda e, t=t: self.remove_target(t))
            pk = tk.Label(head, text="▶" if paused else "⏸", bg="#e4e6e9" if paused else "#ffffff",
                          fg="#8a94a0", font=("Segoe UI Symbol", 10),
                          relief="raised", borderwidth=1, padx=7, pady=2, cursor="hand2")
            pk.pack(side="right", padx=(0, 4), pady=(4, 0))
            pk.bind("<Button-1>", lambda e, t=t: self.toggle_target(t))
            cp = tk.Label(head, text="⧉", bg="#ffffff", fg=TITLE_BG, font=("Segoe UI Symbol", 10),
                          relief="raised", borderwidth=1, padx=7, pady=2, cursor="hand2")
            cp.pack(side="right", padx=(0, 4), pady=(4, 0))
            cp.bind("<Button-1>", lambda e, t=t: self.copy_one(t))
            txt = tk.Text(f, height=2, wrap="word", relief="flat",
                          bg="#efefef" if paused else "white", fg="#aaaaaa" if paused else "#333333",
                          font=(FONT, 10), state="disabled", highlightthickness=0)
            txt.pack(fill="x", padx=8, pady=(2, 6))
            txt.bind("<MouseWheel>", self._card_wheel)   # 卡片上滚轮滚列表，避免双滚动
            # P-019：高度自适应内容——<Configure> 在宽度变化（resize 重排）后再触发重算
            txt.bind("<Configure>", lambda e, t=t: self._fit_card_text(t))
            self.cards[t] = {"frame": f, "text": txt, "status": st, "pause": pk}
        self.scroll.refresh()
        self._update_estimate()

    def _fit_card_text(self, target):
        """P-019：卡片译文高度自适应内容（displaylines＝折行后的真实显示行数）。"""
        info = self.cards.get(target)
        if info is None:
            return
        txt = info["text"]
        try:
            n = int(txt.tk.call(txt._w, "count", "-displaylines", "1.0", "end-1c"))
        except (tk.TclError, ValueError, TypeError):
            return
        n = card_height_for(n)
        if int(txt.cget("height")) != n:
            txt.configure(height=n)

    def toggle_target(self, target):
        """P-020：临时停用/恢复一门目标语（会话级——清单不丢，重启全恢复；
        停用者退出本次翻译省额度，旧译文保留置灰、⧉ 仍可复制）。"""
        paused = target not in self._paused
        if paused:
            self._paused.add(target)
        else:
            self._paused.discard(target)
        info = self.cards.get(target)
        if info is not None:
            info["pause"].configure(text="▶" if paused else "⏸",
                                    bg="#e4e6e9" if paused else "#ffffff")
            info["text"].configure(bg="#efefef" if paused else "white",
                                   fg="#aaaaaa" if paused else "#333333")
            self._set_card_status(info, tr("card_paused") if paused else tr("card_pending"),
                                  "#999999")
            self.scroll.refresh()
        self._update_estimate()

    def _card_wheel(self, e):
        """卡片译文上的滚轮滚卡片列表（Text 类默认滚动关掉，避免双滚动）。"""
        self.scroll.canvas.yview_scroll(-1 if e.delta > 0 else 1, "units")
        return "break"

    def remove_target(self, target):
        self.cfg["targets"] = [t for t in self.cfg["targets"] if t != target]
        self._paused.discard(target)
        self.rebuild_cards()
        save_config_file(self.cfg)           # P-021：改动点即时落盘，不等 ✕ 退出

    # ---- 翻译主流程

    def _on_ctrl_enter(self, _e):
        self.translate_all()
        return "break"

    def _on_input_key(self, _e):
        self._update_estimate()
        if self.cfg.get("auto_translate") and not self._busy:
            if self._auto_after:
                self.root.after_cancel(self._auto_after)
            self._auto_after = self.root.after(AUTO_DELAY_MS, self.translate_all)

    def _update_estimate(self):
        text = self.input.get("1.0", "end").strip()
        if not text:
            self.set_status(tr("status_ready"))
            return
        n = sum(1 for t in active_targets(self.cfg["targets"], self._paused)
                if cache_key(text, t, self._model_type()) not in self.cache)
        self.set_status(tr("hint_estimate", total=len(text) * n, chars=len(text), langs=n)
                        if n else tr("hint_cache_all"))

    def _model_type(self):
        return "quality_optimized" if self.cfg.get("model_quality") else None

    def translate_all(self):
        if self._busy:
            return
        if self._auto_after:
            self.root.after_cancel(self._auto_after)
            self._auto_after = None
        text = self.input.get("1.0", "end").strip()
        if not text:
            self.set_status(tr("status_input_empty"), warn=True)
            return
        if not self.key:
            self.set_status(tr("status_need_key"), err=True)
            self.open_settings()
            return
        targets = active_targets(self.cfg["targets"], self._paused)
        if not targets:
            self.set_status(tr("status_all_paused") if self.cfg["targets"]
                            else tr("status_need_target"), warn=True)
            return
        self._busy = True
        self.btn_go.configure(text=tr("btn_translating"), bg="#8a94a0")
        for t, c in self.cards.items():
            if t not in self._paused:            # 停用卡不置「…」（P-020）
                self._set_card_status(c, "…", "#999999")
        threading.Thread(target=self._worker, args=(text, targets), daemon=True).start()

    def _worker(self, text, targets):
        q = self.msgq
        host = pick_host(self.key, self.cfg.get("host_mode", "auto"))
        model = self._model_type()
        for i, t in enumerate(targets, 1):
            q.put(("progress", i, len(targets)))
            ck = cache_key(text, t, model)
            hit = self.cache.get(ck)
            if hit:
                q.put(("card", t, hit.get("text", ""), hit.get("detected", ""),
                       hit.get("billed", 0), True))
                continue
            try:
                tr = translate_text(self.key, host, text, t, model)
            except QuotaError as e:
                q.put(("quota", t, str(e)))
                break
            except ApiError as e:
                q.put(("card_err", t, str(e)))
                continue
            det = tr.get("detected_source_language", "")
            billed = tr.get("billed_characters", 0)
            out = tr.get("text", "")
            self.cache[ck] = {"target": t, "text": out, "detected": det,
                              "billed": billed, "ts": time.time()}
            if self.cfg.get("save_history"):
                append_history(self.history, {
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "source": text, "target": t, "detected": det, "result": out,
                })
            q.put(("card", t, out, det, billed, False))
        pruned = cache_prune(self.cache)
        if pruned is not self.cache:
            self.cache = pruned
        save_cache_file(self.cache)
        save_history_file(self.history)
        q.put(("done",))

    def _poll(self):
        try:
            while True:
                msg = self.msgq.get_nowait()
                kind = msg[0]
                if kind == "progress":
                    self.set_status(tr("status_translating_progress", i=msg[1], n=msg[2]))
                elif kind == "card":
                    self._on_card_ok(*msg[1:])
                elif kind == "card_err":
                    self._on_card_err(msg[1], msg[2])
                elif kind == "quota":
                    self._on_quota(msg[1], msg[2])
                elif kind == "usage":
                    self._on_usage(msg[1], msg[2])
                elif kind == "status":           # 后台线程直投状态文案（语言清单拉取失败等，P-010 修复）
                    self.set_status(msg[1], err=True)
                elif kind == "langs":
                    self._langs_cache = msg[1]
                    self.set_status(tr("status_langs_refreshed", n=len(msg[1])))
                elif kind == "done":
                    self._on_done()
        except queue.Empty:
            pass
        self.root.after(80, self._poll)

    def _set_card_status(self, card, text, color):
        card["status"].configure(text=text, fg=color)

    def _set_card_text(self, target, text):
        txt = self.cards[target]["text"]
        txt.configure(state="normal")
        txt.delete("1.0", "end")
        txt.insert("1.0", text)
        txt.configure(state="disabled")
        self._fit_card_text(target)          # P-019：内容变化后重算高度

    def _on_card_ok(self, target, out, det, billed, cached):
        self._set_card_text(target, out)
        if target in self._paused:           # 翻译途中被停用：译文照收（置灰），状态保持已暂停
            return
        if cached:
            self._set_card_status(self.cards[target], tr("card_cached"), OK_FG)
        else:
            self._set_card_status(self.cards[target], tr("card_chars", n=billed) if billed else tr("done"),
                                  "#999999")
        if det:
            self.set_status(tr("hint_detected", lang=det))   # 语种代码紧凑，原生名在卡片头部（P-018）
        self.scroll.refresh()

    def _on_card_err(self, target, msg):
        self._set_card_text(target, msg)
        if target in self._paused:
            return                            # 途中被停用：错误文案照收，状态保持已暂停
        self._set_card_status(self.cards[target], tr("card_failed"), ERR_FG)
        self.scroll.refresh()

    def _on_quota(self, target, msg):
        self.set_status(msg, err=True)
        for t, c in self.cards.items():
            if c["status"].cget("text") == "…":
                self._set_card_status(c, tr("card_quota_out"), ERR_FG)
        self._on_done()

    def _on_done(self):
        if not self._busy:
            return
        self._busy = False
        self.btn_go.configure(text=tr("btn_translate"), bg=TITLE_BG)
        translating_prefix = tr("status_translating_progress").split("{")[0]
        if any(c["status"].cget("text") not in ("…", tr("card_pending")) for c in self.cards.values()):
            self.set_status(tr("done") if self.lbl_status.cget("text").startswith(translating_prefix) else
                            self.lbl_status.cget("text"))
        self._refresh_usage_async()
        self.scroll.refresh()

    def _refresh_usage_async(self, force=False):
        now = time.time()
        if not force and now - self._last_usage_fetch < 60:
            return
        self._last_usage_fetch = now
        if not self.key:
            self.lbl_usage.configure(text=tr("usage_nokey"))
            return
        key, host = self.key, pick_host(self.key, self.cfg.get("host_mode", "auto"))

        def run():
            try:
                c, l = fetch_usage(key, host)
                self.msgq.put(("usage", c, l))
            except ApiError:
                self.msgq.put(("usage_fail",))
        threading.Thread(target=run, daemon=True).start()

    def _on_usage(self, count, limit):
        self.lbl_usage.configure(text=fmt_usage(count, limit))
        pct = count * 100 // max(limit, 1) if limit else 0
        color = "#9fb3c8"
        if pct >= 80:
            color = "#f39c12"
        if pct >= 95:
            color = "#e67e22"
        self.lbl_usage.configure(fg=color)
        # 药丸只在用量告急（≥80%）时长出百分比徽标，平时保持一粒「译」
        badge = f"{pct}%" if (limit and pct >= 80) else ""
        self.lbl_pill_usage.configure(text=badge, fg="#f39c12" if pct < 95 else "#e67e22")
        if self._pill_mode and badge:                # 宽度自适应
            self._pill_w = self._pill_w_now()
            sw = self.root.winfo_screenwidth()
            self.root.geometry(f"{self._pill_w}x{PILL_H}+{sw - self._pill_w}+{self._pill_y}")

    # ---- 复制

    def _copy(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()               # 确保进程内剪贴板即时对外生效
        self.set_status(tr("status_copied"))

    def copy_one(self, target):
        text = self.cards[target]["text"].get("1.0", "end-1c").strip()
        if text:
            self._copy(text)

    def copy_all(self):
        results = [(t, self.cards[t]["text"].get("1.0", "end-1c").strip())
                   for t in active_targets(self.cfg["targets"], self._paused)]
        text = format_copy_all(results)
        if text:
            self._copy(text)

    def clear_input(self):
        self.input.delete("1.0", "end")
        self._update_estimate()

    # ---- 弹窗：设置 / 语言选择 / 历史

    def _center(self, win, w, h):
        win.update_idletasks()
        x = self.root.winfo_x() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_y() + (self.root.winfo_height() - h) // 2
        # 相对主窗居中后，整体夹回当前屏幕内（v0.3.8：矮屏 768 下弹窗 756 曾裁底 68px——
        # 主窗被自愈钳到 y≈148，相对居中算出 y=80，底部按钮行出屏）。
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, min(x, sw - w))
        y = max(0, min(y, sh - h))
        win.geometry(f"{w}x{h}+{x}+{y}")
        # 首拍钳制按内容高度算，但 Toplevel 外框还有标题栏等装饰（映射后才可实测，
        # 探针实测 ≈31px）——Map 后按外框真实占地再钳一拍。收敛式设计：与 Tk geometry
        # 怪癖（首 call 被吞）同族，持续为真的越界条件靠重发自愈（账本 U-006 工艺）。
        def _reclamp(_e=None):
            if not win.winfo_exists():
                return
            dx = max(0, win.winfo_rootx() - win.winfo_x())
            dy = max(0, win.winfo_rooty() - win.winfo_y())
            cx = max(0, min(win.winfo_x(), sw - w - dx))
            cy = max(0, min(win.winfo_y(), sh - h - dy))
            if (cx, cy) != (win.winfo_x(), win.winfo_y()):
                win.geometry(f"{w}x{h}+{cx}+{cy}")
        win.bind("<Map>", _reclamp)

    def open_settings(self):
        if self._settings is not None and self._settings.winfo_exists():
            self._settings.lift()
            return
        win = tk.Toplevel(self.root)
        self._settings = win
        win.title(tr("dlg_settings"))
        win.configure(bg=BG)
        win.resizable(False, False)
        win.transient(self.root)
        # 580 宽：v0.3 起六个 mini 按钮改两行——英文文案更宽，单行会把「关闭」挤成 1px
        #（P-009 同族，en 弹窗实测抓出；两行布局对任何语言都稳）。高度随内容放大：
        # v0.3.4 隐私区加两勾选（544→600），v0.3.6 高 DPI 实测 7 勾选+两行按钮 ≈735——放至 756；
        # v0.3.7 加宽 500→580（P-018 收尾）；v0.3.8 加第 8 勾选（看门狗）+状态行（+44px），
        # 收紧四处分节 padding（-28px）对冲。756 是高 DPI 内容地板不是矮屏许可——矮屏
        # （768，外框还要吃 ≈31px 标题栏）下自适应收缩，探针实测 100%DPI 内容仅需 ≈600。
        dh = min(756, max(560, self.root.winfo_screenheight() - 36))
        self._center(win, 580, dh)

        row = tk.Frame(win, bg=BG)
        row.pack(fill="x", padx=14, pady=(10, 2))
        tk.Label(row, text="DeepL API Key", bg=BG, fg="#333333",
                 font=(FONT, 10, "bold")).pack(anchor="w")
        self.lbl_key_state = tk.Label(row, text=key_masked(self.key), bg=BG, fg="#666666",
                                      font=(FONT, 9))
        self.lbl_key_state.pack(anchor="w")
        self.ent_key = tk.Entry(win, show="•", font=(FONT, 10), relief="flat",
                                highlightthickness=1, highlightbackground="#d0d4d8",
                                highlightcolor=TITLE_BG)
        self.ent_key.pack(fill="x", padx=14, pady=(2, 4))
        tk.Label(win, text=tr("settings_key_hint"),
                 bg=BG, fg="#999999", font=(FONT, 8), wraplength=546, justify="left"
                 ).pack(fill="x", padx=14)

        hr = tk.Frame(win, bg=BG)
        hr.pack(fill="x", padx=14, pady=(6, 0))
        tk.Label(hr, text="host", bg=BG, fg="#333333", font=(FONT, 10, "bold")).pack(anchor="w")
        self.var_host = tk.StringVar(value=self.cfg.get("host_mode", "auto"))
        hrow = tk.Frame(win, bg=BG)
        hrow.pack(fill="x", padx=14)
        for val, label in (("auto", tr("host_auto")), ("free", tr("host_free")), ("pro", tr("host_pro"))):
            tk.Radiobutton(hrow, text=label, variable=self.var_host, value=val,
                           bg=BG, font=(FONT, 9)).pack(side="left", padx=(0, 10))

        hr2 = tk.Frame(win, bg=BG)
        hr2.pack(fill="x", padx=14, pady=(6, 0))
        tk.Label(hr2, text=tr("sec_behavior"), bg=BG, fg="#333333", font=(FONT, 10, "bold")).pack(anchor="w")
        self.var_hist = tk.BooleanVar(value=bool(self.cfg.get("save_history")))
        self.var_quality = tk.BooleanVar(value=bool(self.cfg.get("model_quality")))
        self.var_auto = tk.BooleanVar(value=bool(self.cfg.get("auto_translate")))
        self.var_top = tk.BooleanVar(value=bool(self.cfg.get("topmost")))
        self.var_autostart = tk.BooleanVar(value=autostart_enabled())  # 唯一事实源=注册表，不落 config.json
        self.var_clear_cache = tk.BooleanVar(value=bool(self.cfg.get("clear_cache_on_exit")))
        self.var_clear_history = tk.BooleanVar(value=bool(self.cfg.get("clear_history_on_exit")))
        self.var_wd = tk.BooleanVar(value=bool(self.cfg.get("watchdog_enabled")))
        for label, var, tip in (
                (tr("chk_history"), self.var_hist, ""),
                (tr("chk_quality"), self.var_quality, ""),
                (tr("chk_auto"), self.var_auto, ""),
                (tr("chk_topmost"), self.var_top, ""),
                (tr("chk_autostart"), self.var_autostart, ""),
                (tr("chk_clear_cache"), self.var_clear_cache, ""),
                (tr("chk_clear_history"), self.var_clear_history, ""),
                (tr("chk_watchdog"), self.var_wd, "")):
            tk.Checkbutton(win, text=label, variable=var, bg=BG, font=(FONT, 10),
                           anchor="w").pack(fill="x", padx=14)
        # 看门狗任务实时状态：打开弹窗时真查任务计划程序（唯一事实源=系统，不信任 config 纸面值）
        try:
            wd_state = tr("wd_registered") if watchdog_task_registered() else tr("wd_missing")
        except Exception:
            wd_state = tr("wd_unknown")
        self.lbl_wd_state = tk.Label(win, text=tr("wd_state_line", state=wd_state),
                                     bg=BG, fg="#999999", font=(FONT, 8),
                                     wraplength=546, justify="left", anchor="w")
        self.lbl_wd_state.pack(fill="x", padx=24)

        hr3 = tk.Frame(win, bg=BG)
        hr3.pack(fill="x", padx=14, pady=(6, 0))
        tk.Label(hr3, text=tr("sec_ui_lang"), bg=BG, fg="#333333",
                 font=(FONT, 10, "bold")).pack(anchor="w")
        self.var_ui = tk.StringVar(value=self.cfg.get("ui_lang", "auto"))
        urow = tk.Frame(win, bg=BG)
        urow.pack(fill="x", padx=14)
        for val, label in (("auto", tr("ui_auto")), ("zh", "中文"), ("en", "English")):
            tk.Radiobutton(urow, text=label, variable=self.var_ui, value=val,
                           bg=BG, font=(FONT, 9)).pack(side="left", padx=(0, 10))

        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=14, pady=(10, 10))
        r1 = tk.Frame(btns, bg=BG)
        r1.pack(fill="x")
        r2 = tk.Frame(btns, bg=BG)
        r2.pack(fill="x", pady=(6, 0))

        def mini(row, text, cmd):
            b = tk.Label(row, text=text, bg="#e4e6e9", fg="#333333", font=(FONT, 9),
                         padx=10, pady=3, cursor="hand2")
            b.pack(side="left", padx=(0, 6))
            b.bind("<Button-1>", lambda e: cmd())
        mini(r1, tr("btn_save"), self._apply_settings)          # 行 1：key 与写入类
        mini(r1, tr("btn_delete_key"), self._delete_key)
        mini(r1, tr("btn_close"), win.destroy)
        mini(r2, tr("btn_clear_history"), self._clear_history)  # 行 2：数据操作类
        mini(r2, tr("btn_clear_cache"), self._clear_cache)
        mini(r2, tr("btn_refresh_langs"), self._refresh_langs)

    def _apply_settings(self):
        new_key = self.ent_key.get().strip()
        if new_key:                          # 留空保存 = 维持现状，删除请用「删除 key」
            self.key = new_key
            save_key(new_key)
        self.cfg["save_history"] = bool(self.var_hist.get())
        self.cfg["model_quality"] = bool(self.var_quality.get())
        self.cfg["auto_translate"] = bool(self.var_auto.get())
        self.cfg["topmost"] = bool(self.var_top.get())
        self.cfg["clear_cache_on_exit"] = bool(self.var_clear_cache.get())
        self.cfg["clear_history_on_exit"] = bool(self.var_clear_history.get())
        self.cfg["host_mode"] = self.var_host.get()
        self.cfg["ui_lang"] = self.var_ui.get()
        self.cfg["watchdog_enabled"] = bool(self.var_wd.get())
        save_config_file(self.cfg)
        self.root.attributes("-topmost", bool(self.cfg["topmost"]))
        self._update_pin()
        _as_err = None           # 自启差量生效：勾选状态与注册表翻转了才写（U-004）
        try:
            if bool(self.var_autostart.get()) != autostart_enabled():
                (autostart_enable if self.var_autostart.get() else autostart_disable)()
        except OSError as e:
            _as_err = e          # 留到弹窗关闭后统一报，免被「设置已保存」覆盖
        _wd_err = None           # 看门狗开关落系统：勾=upsert 注册，不勾=注销（均幂等）；
        try:                     # 勾着重存一次设置也安全（兼当仓库移动后的自愈入口）
            if self.var_wd.get():
                watchdog_task_enable()
            else:
                watchdog_task_disable()
        except Exception as e:
            _wd_err = e
        new_lang = resolve_ui_lang(self.cfg.get("ui_lang", "auto"))
        lang_switched = new_lang != _UI_LANG
        if lang_switched:
            set_ui_lang(new_lang)        # 立即生效：后续消息/新开弹窗用新语言，主窗静态文字同步刷新
            self._retext_static()
        self.lbl_key_state.configure(text=key_masked(self.key))
        self._update_estimate()
        self._refresh_usage_async(force=True)
        if self._settings is not None and self._settings.winfo_exists():
            self._settings.destroy()
        if _as_err is None and _wd_err is None:
            self.set_status(tr("status_ui_lang_switched") if lang_switched else tr("status_settings_saved"))
        else:
            msg = tr("status_autostart_fail", e=_as_err) if _as_err else ""
            if _wd_err is not None:
                msg = (msg + " " if msg else "") + tr("status_watchdog_fail", e=_wd_err)
            self.set_status(msg, err=True)

    def _retext_static(self):
        """界面语言切换后即时刷新主窗静态文字（弹窗每次打开本来就会按当前语言重建）。"""
        self.btn_go.configure(text=tr("btn_translate"))
        self.btn_clear.configure(text=tr("btn_clear"))
        self.btn_copy_all.configure(text=tr("btn_copy_all"))
        self.lbl_add.configure(text=tr("add_lang"))
        self.rebuild_cards()             # 卡片「待翻译/复制」等标签随语言刷新；译文正文不受影响

    def _delete_key(self):
        if messagebox.askokcancel(tr("btn_delete_key"), tr("mb_delete_key")):
            self.key = None
            save_key(None)
            self.lbl_key_state.configure(text=key_masked(None))
            self.lbl_usage.configure(text=tr("usage_nokey"))
            self.set_status(tr("status_key_deleted"))

    def _clear_history(self):
        if messagebox.askokcancel(tr("btn_clear_history"), tr("mb_clear_hist", n=len(self.history))):
            self.history.clear()
            save_history_file(self.history)
            if self._history_win is not None and self._history_win.winfo_exists():
                self._history_win.destroy()
            self.set_status(tr("status_history_cleared"))

    def _clear_cache(self):
        if messagebox.askokcancel(tr("btn_clear_cache"), tr("mb_clear_cache")):
            self.cache.clear()
            save_cache_file(self.cache)
            self._update_estimate()
            self.set_status(tr("status_cache_cleared"))

    def _refresh_langs(self):
        if not self.key:
            self.set_status(tr("status_langs_need_key"), warn=True)
            return
        self.set_status(tr("status_langs_fetching"))
        key, host = self.key, pick_host(self.key, self.cfg.get("host_mode", "auto"))

        def run():
            try:
                langs = fetch_target_languages(key, host)
                self.msgq.put(("langs", langs))
            except ApiError as e:
                self.msgq.put(("status", tr("status_langs_failed", e=e)))
        threading.Thread(target=run, daemon=True).start()

    # ---- 语言选择器

    def available_langs(self):
        if self._langs_cache:
            return [(c, n) for c, n, _f in self._langs_cache]
        return FALLBACK_LANGS

    def open_picker(self):
        if self._picker is not None and self._picker.winfo_exists():
            self._picker.lift()
            return
        win = tk.Toplevel(self.root)
        self._picker = win
        win.title(tr("dlg_picker"))
        win.configure(bg=BG)
        win.transient(self.root)
        self._center(win, 380, 460)
        draft = {t: lang_name(t) for t in self.cfg["targets"]}

        top = tk.Frame(win, bg=BG)
        top.pack(fill="x", padx=12, pady=(12, 4))
        tk.Label(top, text=tr("lbl_search"), bg=BG, fg="#666666", font=(FONT, 9)).pack(side="left")
        ent = tk.Entry(top, font=(FONT, 10), relief="flat", highlightthickness=1,
                       highlightbackground="#d0d4d8", highlightcolor=TITLE_BG)
        ent.pack(side="left", fill="x", expand=True)
        tk.Label(win, text=tr("lbl_selected", n=len(draft), max=TARGETS_MAX),
                 bg=BG, fg="#999999", font=(FONT, 8), anchor="w").pack(fill="x", padx=12)
        lbl_count = win.winfo_children()[-1]

        sf = ScrollFrame(win)
        sf.pack(fill="both", expand=True, padx=12, pady=4)
        rows = {}

        def redraw(filter_=""):
            for w in sf.inner.winfo_children():
                w.destroy()
            f = filter_.strip().lower()
            for code, name in self.available_langs():
                hay = f"{code} {name}".lower()
                if f and f not in hay:
                    continue
                on = code in draft
                r = tk.Label(sf.inner, text=f"{'✔' if on else '　'}  {name}  {code}",
                             bg="#dfe3ea" if on else BG, fg="#333333", font=(FONT, 10),
                             anchor="w", padx=8, pady=2)
                r.pack(fill="x")
                r.bind("<Button-1>", lambda e, c=code, n=name: toggle(c, n))
                rows[code] = r
            sf.refresh()

        def toggle(code, name):
            if code in draft:
                del draft[code]
            else:
                if len(draft) >= TARGETS_MAX:
                    messagebox.showinfo(tr("mb_notice"), tr("mb_targets_max", n=TARGETS_MAX), parent=win)
                    return
                draft[code] = name
            lbl_count.configure(text=tr("lbl_selected", n=len(draft), max=TARGETS_MAX))
            redraw()

        def apply():
            if len(draft) > TARGETS_MAX:
                return
            order = [c for c, _n in self.available_langs() if c in draft]
            for c in draft:                      # 兜底：动态清单里没有的已选语也保留
                if c not in order:
                    order.append(c)
            self.cfg["targets"] = order
            self._paused &= set(order)       # 清单里已删的语种，停用记录一并清掉
            self.rebuild_cards()
            save_config_file(self.cfg)       # P-021：改动点即时落盘，不等 ✕ 退出
            win.destroy()

        ent.bind("<KeyRelease>", lambda e: redraw(ent.get()))
        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=12, pady=(4, 12))
        ok = tk.Label(btns, text=tr("btn_ok"), bg=TITLE_BG, fg="white", font=(FONT, 10),
                      padx=16, pady=3, cursor="hand2")
        ok.pack(side="right")
        ok.bind("<Button-1>", lambda e: apply())
        redraw()
        ent.focus_set()
        if self.key and not self._langs_cache:
            self._refresh_langs()

    # ---- 历史弹窗

    def open_history(self):
        if self._history_win is not None and self._history_win.winfo_exists():
            self._history_win.lift()
            return
        win = tk.Toplevel(self.root)
        self._history_win = win
        win.title(tr("dlg_history", n=min(len(self.history), 200)))
        win.configure(bg=BG)
        win.transient(self.root)
        self._center(win, 520, 420)
        if not self.cfg.get("save_history"):
            tk.Label(win, text=tr("hist_disabled"), bg=BG, fg="#999999",
                     font=(FONT, 9)).pack(fill="x", padx=12, pady=(10, 0))
        data = list(reversed(self.history[-200:]))
        lb = tk.Listbox(win, font=(FONT, 9), relief="flat", bg="white",
                        highlightthickness=1, highlightbackground="#d0d4d8",
                        activestyle="none")
        lb.pack(fill="both", expand=True, padx=12, pady=10)
        for h in data:
            lb.insert("end", f"{h.get('ts', '')[5:16]}  [{lang_name(h.get('target', ''))}]  "
                             f"{h.get('source', '')[:28]} → {h.get('result', '')[:28]}")

        def backfill(_e):
            sel = lb.curselection()
            if not sel:
                return
            h = data[sel[0]]
            self.input.delete("1.0", "end")
            self.input.insert("1.0", h.get("source", ""))
            self._update_estimate()
            win.lift()
        lb.bind("<Double-Button-1>", backfill)
        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=12, pady=(0, 12))
        tk.Label(bar, text=tr("hist_backfill"), bg=BG, fg="#999999", font=(FONT, 8)).pack(side="left")
        clr = tk.Label(bar, text=tr("btn_clear_history"), bg="#e4e6e9", fg=ERR_FG, font=(FONT, 9),
                       padx=10, pady=2, cursor="hand2")
        clr.pack(side="right")
        clr.bind("<Button-1>", lambda e: (self._clear_history_with_win(win)))

    def _clear_history_with_win(self, win):
        if messagebox.askokcancel(tr("btn_clear_history"), tr("mb_clear_hist", n=len(self.history))):
            self.history.clear()
            save_history_file(self.history)
            win.destroy()
            self.set_status(tr("status_history_cleared"))

    # ---- 杂项

    def toggle_topmost(self):
        self.cfg["topmost"] = not bool(self.cfg.get("topmost"))
        self.root.attributes("-topmost", bool(self.cfg["topmost"]))
        self._update_pin()
        save_config_file(self.cfg)           # P-021：改动点即时落盘，不等 ✕ 退出

    def _update_pin(self):
        on = bool(self.cfg.get("topmost"))
        self.lbl_pin.configure(text="钉", fg="#2ecc71" if on else "#c8d0d8")

    def set_status(self, text, warn=False, err=False):
        self.lbl_status.configure(text=text, fg=ERR_FG if err else ("#b9770e" if warn else "#8a94a0"))

    def _store_geometry(self):
        """把当前窗口位置同步进 cfg（药丸态按展开位换算，与 _exit_pill 的还原规则一致）。
        展开态先 update_idletasks：刚发出的 geometry 请求要等配置事件回来 winfo 才是真值
        （main() 里 --minimized 折叠前同款处理），否则松手瞬间存到的是上一拍的位置。"""
        if self._pill_mode:                  # 药丸态：把展开位换算回去存档
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            w, h = self._normal_size
            self.cfg["window"] = {"x": max(0, sw - w), "y": max(0, min(self._pill_y, sh - h)),
                                  "w": w, "h": h}
        else:
            self.root.update_idletasks()
            self.cfg["window"] = {"x": self.root.winfo_x(), "y": self.root.winfo_y(),
                                  "w": self.root.winfo_width(), "h": self.root.winfo_height()}
        self.cfg["pill_y"] = self._pill_y

    def quit_app(self):
        self._store_geometry()
        save_config_file(self.cfg)
        save_cache_file(self.cache)
        save_history_file(self.history)
        self.root.destroy()


# ---------------------------------------------------------------- 数据文件落盘封装（便于测试重定向）

def save_config_file(cfg):
    save_json(CONFIG_FILE, cfg)


def save_cache_file(cache):
    save_json(CACHE_FILE, cache)


def save_history_file(history):
    save_json(HISTORY_FILE, history)


# ---------------------------------------------------------------- 自检（不碰真实数据、不发网络请求）

def run_smoke():
    import tempfile
    global CONFIG_FILE, KEY_FILE, CACHE_FILE, HISTORY_FILE, CRASH_LOG
    tmp = tempfile.mkdtemp(prefix="dq_smoke_")
    CONFIG_FILE = os.path.join(tmp, "config.json")
    KEY_FILE = os.path.join(tmp, ".deepl-key")
    CACHE_FILE = os.path.join(tmp, "cache.json")
    HISTORY_FILE = os.path.join(tmp, "history.json")
    CRASH_LOG = os.path.join(tmp, "dq_exit.log")

    results = []

    def check(name, cond):
        results.append((name, bool(cond)))

    # 1 配置 roundtrip + 默认键补全
    cfg = {"targets": ["DE"]}
    save_config_file(cfg)
    cfg2 = load_config()
    check("config roundtrip", cfg2["targets"] == ["DE"] and "save_history" in cfg2 and cfg2["host_mode"] == "auto")

    # 1b 原子写（P-021）：失败/打断不留半截文件、旧文件原样、临时件清理、目标被占短暂重试
    ap = os.path.join(tmp, "atomic.json")
    save_json(ap, {"a": 1})
    with open(ap, encoding="utf-8") as f:
        a_before = f.read()
    check("atomic write: success leaves no temp file",
          load_json(ap, {}) == {"a": 1} and not os.path.exists(ap + ".tmp"))
    try:
        save_json(ap, {"a": 2, "bad": object()})   # json.dump 流式写出：中途抛错 ≈ 写到一半被打断
        a_raised = False
    except TypeError:
        a_raised = True
    with open(ap, encoding="utf-8") as f:
        a_after = f.read()
    check("atomic write: interrupted write keeps old file",
          a_raised and a_after == a_before and not os.path.exists(ap + ".tmp"))
    real_replace, a_hits = os.replace, []

    def flaky_replace(src, dst):                    # 目标文件被瞬时占用两次后放行
        a_hits.append(1)
        if len(a_hits) < 3:
            raise PermissionError(13, "busy")
        return real_replace(src, dst)

    os.replace = flaky_replace
    try:
        save_json(ap, {"a": 3})
    finally:
        os.replace = real_replace
    check("atomic write: retries when target is briefly locked",
          len(a_hits) == 3 and load_json(ap, {}) == {"a": 3})

    def locked_replace(src, dst):                   # 持续被占：按既有语义静默放弃，旧文件原样
        raise PermissionError(13, "locked")

    os.replace = locked_replace
    try:
        save_json(ap, {"a": 4})
    finally:
        os.replace = real_replace
    check("atomic write: locked target keeps old file, temp removed",
          load_json(ap, {}) == {"a": 3} and not os.path.exists(ap + ".tmp"))
    with open(ap + ".tmp", "w") as f:               # 上次写到一半被硬杀留下的半截件
        f.write('{"a": 9, "tar')
    save_json(ap, {"a": 5})
    check("atomic write: stale temp overwritten, no stray files",
          load_json(ap, {}) == {"a": 5} and not os.path.exists(ap + ".tmp"))

    # 2 key 存取与掩码
    save_key("  abcd1234:fx  ")
    check("key save/strip", load_key() == "abcd1234:fx")
    check("key mask", key_masked("abcd1234:fx") == "已设置（…4:fx）" or key_masked("abcd1234:fx").endswith("4:fx）"))
    save_key(None)
    check("key delete", load_key() is None and key_masked(None) == "未设置")

    # 3 host 选择
    check("host auto fx", pick_host("abc:fx") == HOST_FREE)
    check("host auto pro", pick_host("abcdefg") == HOST_PRO)
    check("host mode free", pick_host("abcdefg", "free") == HOST_FREE)
    check("host override", pick_host("abc:fx", "auto", "http://127.0.0.1:9999") == "http://127.0.0.1:9999")
    check("build_url", build_url(HOST_PRO, "/v2/translate") == "https://api.deepl.com/v2/translate")

    # 4 缓存键与裁剪
    k1 = cache_key("hello", "ZH", None)
    k2 = cache_key("hello", "JA", None)
    k3 = cache_key("hello", "ZH", "quality_optimized")
    check("cache key distinct", k1 != k2 and k1 != k3 and k1 == cache_key("hello", "ZH", None))
    big = {f"k{i}": {"ts": i} for i in range(20)}
    check("cache prune", len(cache_prune(big, limit=10)) == 10 and
          set(cache_prune(big, limit=10)) == {f"k{i}" for i in range(19, 9, -1)})

    # 5 历史 trim 与开关
    hist = []
    for i in range(HISTORY_MAX + 30):
        append_history(hist, {"ts": str(i), "source": "s", "target": "ZH", "detected": "", "result": "r"})
    check("history trim", len(hist) == HISTORY_MAX and hist[0]["ts"] == "30")

    # 6 兜底语言清单
    codes = [c for c, _n in FALLBACK_LANGS]
    check("fallback langs", len(codes) >= 30 and len(codes) == len(set(codes)))
    check("fallback essentials", all(c in codes for c in ("ZH", "EN-US", "JA", "DE", "FR", "RU")))
    check("lang names cover fallback", all(lang_name(c) != c for c in codes))
    check("lang name fallback", lang_name("XX-QQ") == "XX-QQ")

    # 7 错误分类
    check("err 456", isinstance(classify_http_error(456)[0]("x"), QuotaError))
    check("err 400", isinstance(classify_http_error(400)[0]("x"), BadRequest))
    check("err 403", isinstance(classify_http_error(403)[0]("x"), AuthError))
    check("err 429", classify_http_error(429)[0] is ApiError)
    check("err 500", classify_http_error(500)[0] is ApiError)

    # 8 翻译重试纪律（注入 fake，无网络）：429 重试后成功
    calls = []

    def flaky(key, host, method, path, payload=None):
        calls.append(1)
        if len(calls) < 3:
            raise ApiError("过载", status=429)
        return {"translations": [{"text": "你好", "detected_source_language": "EN", "billed_characters": 5}]}
    res = translate_text("k", HOST_FREE, "hello", "ZH", request_fn=flaky)
    check("retry 429 then ok", len(calls) == 3 and res["text"] == "你好")

    calls2 = []

    def quota_now(key, host, method, path, payload=None):
        calls2.append(1)
        raise QuotaError("额度耗尽", status=456)
    try:
        translate_text("k", HOST_FREE, "hello", "ZH", request_fn=quota_now)
        check("quota no retry", False)
    except QuotaError:
        check("quota no retry", len(calls2) == 1)

    # 9 payload 纪律：高质量模式带 model_type，且 target_lang/show_billed_characters 在
    seen = {}

    def spy(key, host, method, path, payload=None):
        seen.update(payload or {})
        return {"translations": [{"text": "x", "detected_source_language": "EN", "billed_characters": 1}]}
    translate_text("k", HOST_FREE, "hello", "ZH", model_type="quality_optimized", request_fn=spy)
    check("payload discipline", seen.get("model_type") == "quality_optimized" and
          seen.get("target_lang") == "ZH" and seen.get("show_billed_characters") is True)

    # 10 复制全部格式（语言名已原生化——U-005）
    check("copy all fmt", format_copy_all([("JA", "こんにちは"), ("ZH", ""), ("DE", "Hallo")]) ==
          "【日本語】こんにちは\n【Deutsch】Hallo")

    # 11 usage 格式
    check("usage fmt", fmt_usage(500000, 500000).startswith("500.0k/500.0k") or "%" in fmt_usage(500000, 500000))

    # 12 数据文件损坏兜底
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        f.write("{broken json")
    check("corrupt cache recover", load_cache() == {} and os.path.exists(CACHE_FILE + ".corrupt"))

    # 13 语言清单回退链：/v3 失败 → /v2?type=target
    def v2only(key, host, method, path, payload=None):
        if path.startswith("/v3"):
            raise ApiError("gone", status=404)
        return [{"language": "DE", "name": "German", "supports_formality": True},
                {"language": "JA", "name": "Japanese", "supports_formality": False}]
    langs = fetch_target_languages("k", HOST_FREE, request_fn=v2only)
    check("langs v2 fallback", [c for c, _n, _f in langs] == ["DE", "JA"]
          and langs[0][2] is True and langs[1][2] is False)

    # 14 /v3 防御性解析：supported_as.translate.target=False 的语种被过滤
    def v3pair(key, host, method, path, payload=None):
        if path.startswith("/v3"):
            return [{"language": "DE", "name": "German",
                     "supported_as": {"translate": {"source": True, "target": True}}},
                    {"language": "EN-US", "name": "English",
                     "supported_as": {"translate": {"target": False}}}]
        raise ApiError("x", status=500)
    langs3 = fetch_target_languages("k", HOST_FREE, request_fn=v3pair)
    check("langs v3 filter", [c for c, _n, _f in langs3] == ["DE"])

    # 15 开机自启（U-004 方案 A）：注册表读写全走 scratch 键，绝不碰真实 Run 键
    cmd = _autostart_cmd()
    check("autostart cmd shape", cmd.startswith('"') and cmd.endswith('" --minimized')
          and '" "' in cmd and ".pyw" in cmd)
    scratch = r"Software\deepl_quick_smoke_test"
    try:
        check("autostart initial off", not autostart_enabled(scratch))
        autostart_enable(scratch)
        check("autostart enable", autostart_enabled(scratch))
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, scratch, 0, winreg.KEY_READ) as k:
            stored = winreg.QueryValueEx(k, AUTOSTART_NAME)[0]
        check("autostart stored cmd", stored == cmd)
        autostart_enable(scratch)                     # upsert（文件移动后重存自愈）
        check("autostart upsert", autostart_enabled(scratch))
        autostart_disable(scratch)
        check("autostart disable", not autostart_enabled(scratch))
        autostart_disable(scratch)                    # 幂等：键值已删，静默成功
        check("autostart disable idempotent", not autostart_enabled(scratch))
    finally:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, scratch)
        except OSError:
            pass

    # 16 单实例互斥（防自启+手动双开叠出两枚药丸）；scratch 名不与真实运行实例冲突
    mname = f"deepl_quick_smoke_{os.getpid()}"
    check("single instance first", acquire_single_instance(mname) is True)
    check("single instance second", acquire_single_instance(mname) is False)

    # 17 界面 i18n（U-005 方案 A）：双语键位齐全 / 回退链 / 探测解析 / 原生语言名
    check("i18n key parity", set(STRINGS_ZH) == set(STRINGS_EN))
    check("i18n values nonempty", all(str(v).strip() for v in
                                      list(STRINGS_ZH.values()) + list(STRINGS_EN.values())))
    check("i18n tr fallback", tr("__nope__") == "__nope__")
    check("i18n tr format", tr("card_chars", n=5) == STRINGS_ZH["card_chars"].format(n=5))
    set_ui_lang("en")
    check("i18n en switch", tr("btn_copy_all") == STRINGS_EN["btn_copy_all"]
          and tr("card_cached") == STRINGS_EN["card_cached"]
          and tr("status_langs_refreshed", n=111) == STRINGS_EN["status_langs_refreshed"].format(n=111))
    set_ui_lang("zh")
    check("ui lang resolve", resolve_ui_lang("auto", "zh") == "zh"
          and resolve_ui_lang("auto", "en") == "en"
          and resolve_ui_lang("zh") == "zh" and resolve_ui_lang("en") == "en"
          and resolve_ui_lang("auto") in ("zh", "en")            # detected 缺席时走系统探测
          and resolve_ui_lang("bogus", "en") == "en")            # 非法 config 值按 auto 处理
    check("locale mapping", _locale_to_lang("zh-CN") == "zh" and _locale_to_lang("en-US") == "en"
          and _locale_to_lang("de-DE") == "en" and _locale_to_lang("") is None)
    check("native lang names", lang_name("JA") == "日本語" and lang_name("DE") == "Deutsch"
          and lang_name("EN-US").startswith("English") and lang_name("ZH") == "简体中文")
    check("default ui_lang auto", load_config()["ui_lang"] == "auto")
    check("privacy switches default off", load_config()["clear_cache_on_exit"] is False
          and load_config()["clear_history_on_exit"] is False)

    # 18 取证日志与窗口自愈纯函数（U-006 方案 A/B）
    _crashlog("smoke entry test")
    _crashlog("FATAL: smoke traceback test")
    with open(CRASH_LOG, encoding="utf-8") as f:
        lines = f.read().strip().splitlines()
    check("crashlog writes pid/version lines", len(lines) == 2
          and f"pid={os.getpid()}" in lines[0] and f"v{APP_VERSION}" in lines[0]
          and "FATAL:" in lines[1])
    check("clamp inside stays", _clamp_xy(100, 100, 400, 600, 1920, 1080) == (100, 100))
    check("clamp right/bottom edge", _clamp_xy(5000, 800, 400, 600, 1920, 1080) == (1520, 480))
    check("clamp negative", _clamp_xy(-50, -20, 400, 600, 1920, 1080) == (0, 0))
    check("clamp oversized window", _clamp_xy(100, 100, 2000, 1200, 1920, 1080) == (0, 0))

    # 19 v0.3.7：topmost 真实样式位（U-006 盲区修复）+ P-019 卡片高度 + P-020 停用过滤
    check("real topmost invalid hwnd", _is_real_topmost(0) is False and _is_real_topmost(None) is False)
    check("band-loss invalid hwnd", _lost_topmost_band(0, 10, 10, 39, 30) is False
          and _lost_topmost_band(None, 10, 10, 39, 30) is False)
    check("card height floor", card_height_for(0) == 2 and card_height_for(1) == 2
          and card_height_for(5) == 5 and card_height_for(120) == 120)
    check("active targets filter", active_targets(["EN", "JA", "ZH"], {"ZH"}) == ["EN", "JA"]
          and active_targets(["EN", "JA"], {"EN", "JA"}) == []
          and active_targets(["EN"], set()) == ["EN"])

    # 20 看门狗保活（U-007）：判活/判据纯函数 + 任务定义 XML + schtasks roundtrip
    # （scratch 平铺任务名、不武装触发器——自检零副作用，绝不触碰真实任务）
    check("watchdog default off", load_config()["watchdog_enabled"] is False)
    m2 = f"deepl_quick_smoke_alive_{os.getpid()}"
    check("wd alive none", _instance_alive(m2) is False)
    check("wd alive held", (acquire_single_instance(m2), _instance_alive(m2))[1] is True)
    check("wd revive no-log", wd_should_revive(None) is True)
    check("wd revive clean", wd_should_revive("[2026-11-17 10:00:00 pid=1] v0.3.8 exit: clean (mainloop returned)") is False)
    check("wd revive startup", wd_should_revive("[2026-11-17 10:00:00 pid=1] v0.3.8 startup") is True)
    check("wd revive fatal", wd_should_revive("[2026-11-17 10:00:00 pid=1] v0.3.8 FATAL: traceback") is True)
    check("wd revive mutex", wd_should_revive("[2026-11-17 10:00:00 pid=1] v0.3.8 exit: mutex busy") is True)
    check("wd revive revived", wd_should_revive("[2026-11-17 10:00:00 pid=1] v0.3.8 startup (revived)") is True)
    with open(CRASH_LOG, "w", encoding="utf-8") as f:
        f.write("[1] app line A\n[2] wd-check: alive\n[3] wd-check: skip\n")
    check("wd tail skips audit", _log_tail_app_line() == "[1] app line A")
    with open(CRASH_LOG, "w", encoding="utf-8") as f:
        f.write("   \n")
    check("wd tail empty", _log_tail_app_line() is None)
    check("wd tail missing", _log_tail_app_line(os.path.join(tmp, "no_such.log")) is None)
    xml_arm = _watchdog_task_xml(start="2030-01-01T00:00:00", arm_triggers=True)
    xml_bare = _watchdog_task_xml(start="2030-01-01T00:00:00", arm_triggers=False)
    check("wd xml action", "--watchdog-check" in xml_bare and "InteractiveToken" in xml_bare
          and "deepl_quick" in xml_bare and "<Command>" in xml_bare)
    check("wd xml triggers armed", f"PT{WATCHDOG_INTERVAL_MIN}M" in xml_arm
          and "EventID=507" in xml_arm and "&lt;QueryList&gt;" in xml_arm)
    check("wd xml triggers bare", "<TimeTrigger>" not in xml_bare and "<EventTrigger>" not in xml_bare)
    import xml.etree.ElementTree as ET
    try:
        ET.fromstring(xml_arm)
        ET.fromstring(xml_bare)
        wf = True
    except ET.ParseError:
        wf = False
    check("wd xml wellformed", wf)
    scratch_task = r"\deepl_quick_smoke_watchdog"   # 平铺根下：注销后不留空目录
    try:
        check("wd task initial absent", not watchdog_task_registered(scratch_task))
        watchdog_task_enable(scratch_task, arm_triggers=False)
        check("wd task created", watchdog_task_registered(scratch_task))
        watchdog_task_enable(scratch_task, arm_triggers=False)
        check("wd task upsert", watchdog_task_registered(scratch_task))
    finally:
        watchdog_task_disable(scratch_task)
    check("wd task removed", not watchdog_task_registered(scratch_task))
    watchdog_task_disable(scratch_task)
    check("wd task disable idempotent", not watchdog_task_registered(scratch_task))

    passed = sum(1 for _n, ok in results if ok)
    for name, ok in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    print(f"deepl-quick smoke: {passed}/{len(results)} passed (数据目录: {tmp})")
    return 0 if passed == len(results) else 1


def main():
    if "--watchdog-check" in sys.argv:      # 短命检查模式：不写 startup 行（会污染末行判据）
        sys.exit(run_watchdog_check())
    _crashlog("startup (revived)" if "--revived" in sys.argv else "startup")
    if not acquire_single_instance():
        _crashlog("exit: mutex busy (another instance already running)")
        return                   # 已有实例在跑（自启的那枚药丸就在右缘）——静默退出
    try:
        root = tk.Tk()
        app = App(root)
        if "--minimized" in sys.argv:
            root.update_idletasks()  # 先让 _restore_window 的 geometry 落地，折叠取到的尺寸才真实
            app._enter_pill(force=True)   # force：登录启动时指针可能恰在窗区，不许弹回全窗
        root.mainloop()
        _crashlog("exit: clean (mainloop returned)")   # 用户主动 ✕ 关闭走这里
    except Exception:
        _crashlog("FATAL: " + traceback.format_exc())
        raise


if __name__ == "__main__":
    if "--smoke" in sys.argv:
        sys.exit(run_smoke())
    main()
