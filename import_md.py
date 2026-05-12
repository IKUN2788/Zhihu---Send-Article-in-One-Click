import json
import os
import sys
import uuid
import glob
import re
from collections.abc import Iterable

import markdown
import requests

from PyQt5.QtCore import QThread, Qt, pyqtSignal, QUrl
from PyQt5.QtGui import QFont, QIcon
from PyQt5.QtWebEngineWidgets import QWebEngineView, QWebEngineProfile
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QSizePolicy,
    QWidget,
    QDialog,
    QVBoxLayout,
    QProgressBar,
)


ZH_CONVERT_URL = "https://www.zhihu.com/api/v4/document/convert"
ZL_DRAFT_CREATE_URL = "https://zhuanlan.zhihu.com/api/articles/drafts"
ZL_DRAFT_PATCH_URL = "https://zhuanlan.zhihu.com/api/articles/{article_id}/draft"
ZL_DRAFT_EDIT_URL = "https://zhuanlan.zhihu.com/p/{article_id}/edit"


def parse_cookie_string(cookie_text: str) -> dict:
    cookies = {}
    for part in cookie_text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            cookies[k] = v
    return cookies


def default_headers() -> dict:
    return {
        "accept": "*/*",
        "origin": "https://zhuanlan.zhihu.com",
        "referer": "https://zhuanlan.zhihu.com/write",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/123.0.0.0 Safari/537.36"
        ),
        "x-requested-with": "fetch",
    }


def read_text_file(path: str) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except Exception:
            continue
    with open(path, "rb") as f:
        return f.read().decode("utf-8", errors="replace")


def escape_html(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def extract_title_from_md_text(md_text: str, fallback: str) -> str:
    for line in md_text.splitlines():
        t = line.strip()
        if not t:
            continue
        if t.startswith("# "):
            return t[2:].strip() or fallback
        if t.startswith("#"):
            return t.lstrip("#").strip() or fallback
        break
    return fallback


def strip_first_h1(md_text: str) -> str:
    lines = md_text.splitlines()
    for idx, line in enumerate(lines):
        if line.strip().startswith("# "):
            rest = lines[idx + 1 :]
            while rest and not rest[0].strip():
                rest = rest[1:]
            return "\n".join(rest)
        if line.strip():
            break
    return md_text


def markdown_to_html(md_text: str) -> str:
    body_md = strip_first_h1(md_text)
    html = markdown.markdown(
        body_md,
        extensions=[
            "extra",
            "fenced_code",
            "tables",
            "sane_lists",
        ],
        output_format="html5",
    )
    # 知乎编辑器会在没有段落标签时自动换行，多余的换行符会导致空行
    # 但是代码块里的 \n 不能删，否则代码就全挤在一行了
    # 我们可以用正则把不在 <pre> 标签里的 \n 删掉
    import re
    # 分割出 <pre> 标签块和普通文本块
    parts = re.split(r'(<pre.*?>.*?</pre>)', html, flags=re.DOTALL)
    for i in range(len(parts)):
        # 偶数索引是普通文本，奇数索引是 <pre> 块
        if i % 2 == 0:
            parts[i] = parts[i].replace('\n', '')
    
    html = "".join(parts)
    return html


def extract_html_from_convert(parsed: dict | None, text: str) -> str | None:
    if isinstance(parsed, dict):
        for k in ("html", "content"):
            v = parsed.get(k)
            if isinstance(v, str) and v.strip():
                return v

        data = parsed.get("data")
        if isinstance(data, dict):
            for k in ("html", "content"):
                v = data.get(k)
                if isinstance(v, str) and v.strip():
                    return v

        result = parsed.get("result")
        if isinstance(result, dict):
            for k in ("html", "content"):
                v = result.get(k)
                if isinstance(v, str) and v.strip():
                    return v

        def looks_like_html(s: str) -> bool:
            t = s.strip()
            if not t.startswith("<"):
                return False
            return any(x in t[:200].lower() for x in ("<p", "<h", "<pre", "<blockquote", "<ul", "<ol", "<img", "<table"))

        def walk(node) -> Iterable[tuple[str | None, object]]:
            if isinstance(node, dict):
                for kk, vv in node.items():
                    yield kk, vv
            elif isinstance(node, list):
                for vv in node:
                    yield None, vv

        best = None
        stack = [parsed]
        seen = set()
        while stack:
            cur = stack.pop()
            cid = id(cur)
            if cid in seen:
                continue
            seen.add(cid)
            for kk, vv in walk(cur):
                if isinstance(vv, str) and vv.strip():
                    if kk in {"html", "content"} and looks_like_html(vv):
                        return vv
                    if best is None and looks_like_html(vv):
                        best = vv
                elif isinstance(vv, (dict, list)):
                    stack.append(vv)
        if best is not None:
            return best

    if isinstance(text, str) and text.strip().startswith("<"):
        return text
    return None


def is_md_file(path: str) -> bool:
    ext = os.path.splitext(path)[1].lower()
    return ext in {".md", ".markdown"}


def expand_paths(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        if os.path.isfile(p) and is_md_file(p):
            out.append(p)
        elif os.path.isdir(p):
            for fp in glob.glob(os.path.join(p, "**/*.*"), recursive=True):
                if os.path.isfile(fp) and is_md_file(fp):
                    out.append(fp)
    seen = set()
    uniq: list[str] = []
    for p in out:
        ap = os.path.abspath(p)
        if ap in seen:
            continue
        seen.add(ap)
        uniq.append(ap)
    return uniq


COOKIE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.json")

def load_cookies() -> dict:
    if os.path.exists(COOKIE_FILE):
        try:
            with open(COOKIE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_cookies(cookies: dict):
    try:
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            json.dump(cookies, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"保存 cookie 失败: {e}")


class ZhihuLoginDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("扫码登录知乎")
        self.resize(800, 600)
        self.cookies = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        
        self.browser = QWebEngineView(self)
        layout.addWidget(self.browser)

        # 监听 Cookie
        self.profile = QWebEngineProfile.defaultProfile()
        self.cookie_store = self.profile.cookieStore()
        self.cookie_store.cookieAdded.connect(self._on_cookie_added)

        # 监听 URL 变化
        self.browser.urlChanged.connect(self._on_url_changed)

        # 先清理掉旧的 cookie，避免旧的失效状态影响
        self.cookie_store.deleteAllCookies()

        # 加载知乎登录页
        self.browser.load(QUrl("https://www.zhihu.com/signin"))

    def _on_cookie_added(self, cookie):
        domain = cookie.domain()
        if "zhihu.com" in domain:
            name = str(cookie.name(), "utf-8")
            value = str(cookie.value(), "utf-8")
            self.cookies[name] = value

    def _on_url_changed(self, url: QUrl):
        # 登录成功后，知乎一般会跳转回首页 https://www.zhihu.com/ 或其他非 signin 页面
        url_str = url.toString()
        if "zhihu.com" in url_str and "signin" not in url_str:
            # 检查是否有关键的登录 cookie z_c0
            if "z_c0" in self.cookies:
                self.accept()


def dict_to_cookie_string(d: dict) -> str:
    return "; ".join([f"{k}={v}" for k, v in d.items()])


def zhihu_convert_markdown(
    file_path: str,
    cookie_dict: dict,
    scene: str,
    content_token: str | None,
    timeout_sec: int = 30,
) -> tuple[int, str, dict | None]:
    headers = default_headers()
    data = {
        "task_id": str(uuid.uuid4()),
        "scene": scene,
    }
    if content_token is not None:
        data["content_token"] = content_token

    with open(file_path, "rb") as f:
        files = {
            "document": (os.path.basename(file_path), f, "text/markdown"),
        }
        resp = requests.post(
            ZH_CONVERT_URL,
            headers=headers,
            cookies=cookie_dict,
            data=data,
            files=files,
            timeout=timeout_sec,
        )

    text = resp.text
    parsed = None
    try:
        parsed = resp.json()
    except Exception:
        parsed = None
    return resp.status_code, text, parsed


def zhuanlan_create_draft(
    cookie_dict: dict,
    title: str | None = None,
    content_html: str | None = None,
    table_of_contents: bool = False,
    can_reward: bool = False,
    timeout_sec: int = 30,
) -> tuple[int, dict | str]:
    headers = default_headers()
    body: dict = {"delta_time": 0}
    if title is not None:
        body["title"] = title
    if content_html is not None:
        body["content"] = content_html
        body["table_of_contents"] = table_of_contents
        body["can_reward"] = can_reward
    resp = requests.post(ZL_DRAFT_CREATE_URL, headers=headers, cookies=cookie_dict, json=body, timeout=timeout_sec)
    try:
        return resp.status_code, resp.json()
    except Exception:
        return resp.status_code, resp.text


def zhuanlan_patch_draft(
    article_id: str,
    cookie_dict: dict,
    title: str,
    content_html: str,
    title_image: str | None = None,
    is_title_image_full_screen: bool = False,
    timeout_sec: int = 30,
) -> tuple[int, dict | str]:
    headers = default_headers()
    body = {
        "content": content_html,
        "title": title,
        "titleImage": title_image,
        "isTitleImageFullScreen": is_title_image_full_screen,
    }
    resp = requests.patch(
        ZL_DRAFT_PATCH_URL.format(article_id=article_id),
        headers=headers,
        cookies=cookie_dict,
        json=body,
        timeout=timeout_sec,
    )
    try:
        return resp.status_code, resp.json()
    except Exception:
        return resp.status_code, resp.text


class DropListWidget(QListWidget):
    pathsAdded = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setSelectionMode(QListWidget.ExtendedSelection)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.accept()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if event.mimeData().hasUrls():
            event.accept()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            paths = []
            for url in event.mimeData().urls():
                if not url.isLocalFile():
                    continue
                paths.append(url.toLocalFile())
            self.pathsAdded.emit(paths)
            event.accept()
            return
        super().dropEvent(event)


class ImportWorker(QThread):
    log = pyqtSignal(str)
    progress = pyqtSignal(int, int)
    finished_all = pyqtSignal()

    def __init__(
        self,
        files: list[str],
        cookies: dict,
        scene: str,
        content_token: str | None,
        parent=None,
    ):
        super().__init__(parent)
        self._files = files
        self._cookies = cookies
        self._scene = scene
        self._content_token = content_token
        self._should_stop = False

    def stop(self):
        self._should_stop = True

    def run(self):
        total = len(self._files)
        for idx, fp in enumerate(self._files, start=1):
            if self._should_stop:
                self.log.emit("已停止。")
                break
            self.progress.emit(idx - 1, total)
            self.log.emit(f"导入：{fp}")
            try:
                md_text = read_text_file(fp)
                title = extract_title_from_md_text(md_text, os.path.splitext(os.path.basename(fp))[0])
                html = markdown_to_html(md_text)

                code = 0
                text = ""
                parsed = None
                convert_used = False
                if not html.strip():
                    code, text, parsed = zhihu_convert_markdown(
                        fp,
                        self._cookies,
                        scene=self._scene,
                        content_token=self._content_token,
                    )
                    html = extract_html_from_convert(parsed, text)
                    convert_used = True
                if not html:
                    html = f"<pre>{escape_html(md_text)}</pre>"

                draft_id = None
                create_code, create_body = zhuanlan_create_draft(
                    self._cookies,
                    title=title,
                    content_html=html,
                    table_of_contents=False,
                    can_reward=False,
                )
                if isinstance(create_body, dict):
                    draft_id = create_body.get("id") or create_body.get("draft_id")

                patch_code = 0
                patch_body: dict | str = {}
                if not draft_id:
                    create_code2, create_body2 = zhuanlan_create_draft(self._cookies, title=title)
                    if isinstance(create_body2, dict):
                        draft_id = create_body2.get("id") or create_body2.get("draft_id")
                    if not draft_id:
                        raise RuntimeError(f"创建草稿失败：{create_code} {str(create_body)[:200]}")
                    patch_code, patch_body = zhuanlan_patch_draft(
                        str(draft_id),
                        self._cookies,
                        title=title,
                        content_html=html,
                    )

                if parsed is not None:
                    short = json.dumps(parsed, ensure_ascii=False)[:2000]
                else:
                    short = text[:2000]
                if convert_used:
                    self.log.emit(f"convert 状态码：{code}")
                else:
                    self.log.emit("convert：未使用，直接本地 Markdown -> HTML")
                self.log.emit(f"create_draft 状态码：{create_code}，draft_id：{draft_id}")
                if patch_code:
                    self.log.emit(f"patch_draft 状态码：{patch_code}")
                if patch_code >= 300:
                    self.log.emit(str(patch_body)[:2000])
                self.log.emit(f"草稿链接：{ZL_DRAFT_EDIT_URL.format(article_id=draft_id)}")
                self.log.emit("HTML 预览（截断）：")
                self.log.emit(html[:2000])
                if convert_used:
                    self.log.emit("convert 返回（截断）：")
                    self.log.emit(short)
                self.log.emit("-" * 60)
            except Exception as e:
                self.log.emit(f"失败：{e}")
                self.log.emit("-" * 60)
        self.progress.emit(total, total)
        self.finished_all.emit()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("知乎一键导入 MD（PyQt5）")
        icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "知乎.ico")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        
        self._worker: ImportWorker | None = None
        self._cookies = load_cookies()

        root = QWidget(self)
        self.setCentralWidget(root)

        layout = QGridLayout(root)
        layout.setColumnStretch(0, 1)
        layout.setColumnStretch(1, 2)

        # 登录状态区
        login_row = QHBoxLayout()
        self.login_status_label = QLabel()
        self._update_login_status_label()
        
        self.login_btn = QPushButton("扫码登录")
        self.login_btn.clicked.connect(self._do_login)
        
        self.logout_btn = QPushButton("清除登录")
        self.logout_btn.clicked.connect(self._do_logout)

        login_row.addWidget(self.login_status_label)
        login_row.addWidget(self.login_btn)
        login_row.addWidget(self.logout_btn)
        login_row.addStretch(1)
        layout.addLayout(login_row, 0, 0, 1, 2)

        self.scene_edit = QLineEdit("article")
        layout.addWidget(QLabel("scene"), 2, 0)
        layout.addWidget(self.scene_edit, 2, 1)

        self.token_undefined_cb = QCheckBox("content_token 使用 undefined")
        self.token_undefined_cb.setChecked(True)
        layout.addWidget(self.token_undefined_cb, 3, 0, 1, 2)

        layout.addWidget(QLabel("选择/拖拽 Markdown 文件（可批量，可拖拽文件夹）"), 4, 0, 1, 2)

        self.file_list = DropListWidget()
        self.file_list.pathsAdded.connect(self._on_paths_added)
        self.file_list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout.addWidget(self.file_list, 5, 0, 1, 2)

        btn_row = QHBoxLayout()
        self.add_btn = QPushButton("选择文件")
        self.add_btn.clicked.connect(self._pick_files)
        btn_row.addWidget(self.add_btn)

        self.clear_btn = QPushButton("清空列表")
        self.clear_btn.clicked.connect(self.file_list.clear)
        btn_row.addWidget(self.clear_btn)

        self.start_btn = QPushButton("开始导入")
        self.start_btn.clicked.connect(self._start_import)
        btn_row.addWidget(self.start_btn)

        self.stop_btn = QPushButton("停止")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop_import)
        btn_row.addWidget(self.stop_btn)

        layout.addLayout(btn_row, 6, 0, 1, 2)

        # 进度条
        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFixedHeight(20)
        layout.addWidget(self.progress_bar, 7, 0, 1, 2)

        layout.addWidget(QLabel("日志"), 8, 0, 1, 2)
        self.log_edit = QPlainTextEdit()
        self.log_edit.setReadOnly(True)
        self.log_edit.setMaximumBlockCount(10000)
        self.log_edit.setFont(QFont("Consolas", 10))
        layout.addWidget(self.log_edit, 9, 0, 1, 2)

        self._apply_styles()

    def _apply_styles(self):
        self.setStyleSheet("""
            QMainWindow {
                background-color: #f5f7fa;
            }
            QLabel {
                font-size: 14px;
                color: #333;
                font-weight: bold;
            }
            QLineEdit, QPlainTextEdit, QListWidget {
                border: 1px solid #ccc;
                border-radius: 5px;
                padding: 5px;
                background-color: #fff;
                font-size: 13px;
            }
            QLineEdit:focus, QPlainTextEdit:focus, QListWidget:focus {
                border: 1px solid #0066ff;
            }
            QPushButton {
                background-color: #0066ff;
                color: white;
                border: none;
                border-radius: 5px;
                padding: 8px 15px;
                font-size: 14px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #005ce6;
            }
            QPushButton:pressed {
                background-color: #004ecc;
            }
            QPushButton:disabled {
                background-color: #a0c4ff;
                color: #e0e0e0;
            }
            QCheckBox {
                font-size: 13px;
                color: #333;
            }
            QProgressBar {
                border: 1px solid #ccc;
                border-radius: 5px;
                text-align: center;
                color: #333;
                font-weight: bold;
                background-color: #fff;
            }
            QProgressBar::chunk {
                background-color: #0066ff;
                border-radius: 4px;
            }
        """)

    def _update_login_status_label(self):
        if "z_c0" in self._cookies:
            self.login_status_label.setText("<font color='green'><b>已登录</b></font>（Cookie 已记住）")
        else:
            self.login_status_label.setText("<font color='red'><b>未登录</b></font>（请先扫码登录）")

    def _do_login(self):
        dlg = ZhihuLoginDialog(self)
        if dlg.exec_() == QDialog.Accepted:
            # 更新 cookie
            self._cookies.update(dlg.cookies)
            save_cookies(self._cookies)
            self._update_login_status_label()
            QMessageBox.information(self, "登录成功", "已成功获取登录状态！")

    def _do_logout(self):
        self._cookies = {}
        save_cookies(self._cookies)
        self._update_login_status_label()
        QMessageBox.information(self, "已清除", "已清除本地登录状态。")

    def _append_log(self, msg: str):
        self.log_edit.appendPlainText(msg)

    def _pick_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            "选择 Markdown 文件",
            "",
            "Markdown (*.md *.markdown)",
        )
        self._on_paths_added(paths)

    def _on_paths_added(self, paths: list):
        files = expand_paths([str(p) for p in paths])
        if not files:
            return
        existing = set()
        for i in range(self.file_list.count()):
            existing.add(self.file_list.item(i).data(Qt.UserRole))
        added = 0
        for fp in files:
            if fp in existing:
                continue
            item = QListWidgetItem(os.path.basename(fp))
            item.setToolTip(fp)
            item.setData(Qt.UserRole, fp)
            self.file_list.addItem(item)
            added += 1
        if added:
            self._append_log(f"已添加 {added} 个文件。")

    def _collect_files(self) -> list[str]:
        out = []
        for i in range(self.file_list.count()):
            fp = self.file_list.item(i).data(Qt.UserRole)
            if fp:
                out.append(fp)
        return out

    def _on_progress(self, current: int, total: int):
        if total > 0:
            self.progress_bar.setMaximum(total)
            self.progress_bar.setValue(current)

    def _start_import(self):
        if self._worker is not None and self._worker.isRunning():
            QMessageBox.information(self, "提示", "正在导入中。")
            return

        files = self._collect_files()
        if not files:
            QMessageBox.warning(self, "提示", "请先选择或拖拽 Markdown 文件。")
            return

        cookies = self._cookies
        if not cookies or "z_c0" not in cookies:
            QMessageBox.warning(self, "提示", "请先扫码登录知乎。")
            return

        scene = self.scene_edit.text().strip() or "article"
        content_token = "undefined" if self.token_undefined_cb.isChecked() else None

        self._append_log(f"开始导入：{len(files)} 个文件")
        self.progress_bar.setValue(0)
        self.stop_btn.setEnabled(True)
        self.start_btn.setEnabled(False)
        self.add_btn.setEnabled(False)
        self.clear_btn.setEnabled(False)

        self._worker = ImportWorker(
            files=files,
            cookies=cookies,
            scene=scene,
            content_token=content_token,
            parent=self,
        )
        self._worker.log.connect(self._append_log)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished_all.connect(self._on_finished)
        self._worker.start()

    def _stop_import(self):
        if self._worker is not None and self._worker.isRunning():
            self._worker.stop()
            self._append_log("请求停止中...")

    def _on_finished(self):
        self._append_log("全部完成。")
        self.stop_btn.setEnabled(False)
        self.start_btn.setEnabled(True)
        self.add_btn.setEnabled(True)
        self.clear_btn.setEnabled(True)


def main():
    app = QApplication(sys.argv)
    w = MainWindow()
    w.resize(900, 700)
    w.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
