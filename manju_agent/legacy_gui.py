"""Windows desktop form for the existing production pipeline.

THESIS: paste a script and start production in one familiar window.
FORM: user-requested native dialog; editor left, actual task state right.
STYLE: cool light surfaces, readable Chinese system type, one blue action.
INTERACTION: one-click production, optional storyboard review, persistent drafts.
FINISH: input, worker, recovery, minimum-window layout and launch checks.
"""
from __future__ import annotations

import argparse
import os
import queue
import re
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .desktop import DesktopWorker, DesktopWorkspace, MAX_STORY_CHARACTERS, plan_summary, read_script
from .models import Plan, Settings
from .util import AgentError, WorkspaceLock, digest, read_json, safe_error, write_json

ASPECTS = {"竖屏 9:16": "9:16", "横屏 16:9": "16:9", "方形 1:1": "1:1"}
COLORS = {"background": "#F2F4F7", "surface": "#FFFFFF", "ink": "#1E2938", "muted": "#58677A", "line": "#D3DAE4", "accent": "#245FC5", "error": "#B42318", "success": "#24634A"}


class ComicWindow:
    def __init__(self, window: tk.Tk, root: Path, *, worker_factory=DesktopWorker):
        self.window, self.root = window, root.resolve()
        self.workspace = DesktopWorkspace(root)
        self.worker_factory = worker_factory
        self.events = queue.Queue()
        self.worker = None
        self.busy = False
        self.close_when_done = False
        self.project = None
        self.projects = []
        self.autosave = None
        self.controls = []
        self.settings = Settings()
        self.startup_error = ""
        try:
            self.settings = Settings.load(self.root)
        except Exception as exc:
            self.startup_error = safe_error(exc)
        self.name = tk.StringVar(value="我的漫剧")
        self.seconds = tk.StringVar(value="30")
        self.aspect = tk.StringVar(value="竖屏 9:16")
        self.static_only = tk.BooleanVar(value=True)
        self.retry_failed = tk.BooleanVar(value=False)
        self.retry_unknown = tk.BooleanVar(value=False)
        self.history = tk.StringVar()
        self.status = tk.StringVar(value="等待剧本")
        self.detail = tk.StringVar(value="粘贴文本或导入文件，然后点击一键制作。")
        self.count = tk.StringVar(value="0 / 50,000 字")
        self._build()
        self._load_draft()
        self._refresh_history()
        if self.startup_error:
            self.status.set("请完善配置")
            self.detail.set(self.startup_error)
        self.window.protocol("WM_DELETE_WINDOW", self._close)
        self.window.bind("<Control-Return>", lambda event: self.start("make"))
        self.window.bind("<Control-o>", lambda event: self.import_script())
        self.poll_timer = self.window.after(120, self._drain_events)
        for variable in (self.name, self.seconds, self.aspect, self.static_only):
            variable.trace_add("write", self._input_changed)
        self._update_actions()

    def _build(self):
        w = self.window
        w.title("漫剧制作")
        screen_width, screen_height = w.winfo_screenwidth(), w.winfo_screenheight()
        width, height = min(1120, screen_width - 60), min(810, screen_height - 80)
        w.geometry(f"{width}x{height}+{max(10, (screen_width-width)//2)}+{max(10, (screen_height-height)//2)}")
        w.minsize(920, 670)
        w.configure(background=COLORS["background"])
        tkfont.nametofont("TkDefaultFont").configure(family="Microsoft YaHei UI", size=10)
        tkfont.nametofont("TkTextFont").configure(family="Microsoft YaHei UI", size=11)
        style = ttk.Style(w)
        style.theme_use("clam")
        style.configure("TFrame", background=COLORS["background"])
        style.configure("Paper.TFrame", background=COLORS["surface"])
        style.configure("TLabel", background=COLORS["background"], foreground=COLORS["ink"])
        style.configure("Paper.TLabel", background=COLORS["surface"])
        style.configure("Muted.TLabel", foreground=COLORS["muted"])
        style.configure("PaperMuted.TLabel", background=COLORS["surface"], foreground=COLORS["muted"])
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 20, "bold"))
        style.configure("Section.TLabel", background=COLORS["surface"], font=("Microsoft YaHei UI", 11, "bold"))
        style.configure("TButton", padding=(10, 6), foreground=COLORS["ink"])
        style.configure("Primary.TButton", padding=(22, 10), background=COLORS["accent"], foreground="white", font=("Microsoft YaHei UI", 11, "bold"), borderwidth=0)
        style.map("Primary.TButton", background=[("disabled", "#E0E5ED"), ("pressed", "#17428E"), ("active", "#1D51AB")], foreground=[("disabled", "#657185")])
        style.configure("TEntry", padding=5)
        style.configure("TCombobox", padding=5)
        style.configure("TSpinbox", padding=5)
        style.configure("TProgressbar", background=COLORS["accent"], troughcolor="#E8EDF4", borderwidth=0)
        w.columnconfigure(0, weight=1)
        w.rowconfigure(1, weight=1)

        header = ttk.Frame(w, padding=(24, 18, 24, 16))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="把剧本变成漫剧", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(header, text="输入故事，生成分镜、画面、配音和字幕。", style="Muted.TLabel").grid(row=1, column=0, sticky="w", pady=(5, 0))
        self.doctor_button = ttk.Button(header, text="检查环境", command=lambda: self.start("doctor"))
        self.doctor_button.grid(row=0, column=1, rowspan=2, padx=(12, 0))
        self.controls.append(self.doctor_button)

        body = ttk.Frame(w, padding=(24, 0, 24, 0))
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, minsize=312)
        body.rowconfigure(0, weight=1)
        editor_panel = ttk.Frame(body, style="Paper.TFrame", padding=18)
        editor_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 16))
        editor_panel.columnconfigure(0, weight=1)
        editor_panel.rowconfigure(4, weight=1)
        form = ttk.Frame(editor_panel, style="Paper.TFrame")
        form.grid(row=0, column=0, sticky="ew")
        form.columnconfigure(0, weight=1)
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="项目名称", style="Paper.TLabel").grid(row=0, column=0, sticky="w")
        self.name_entry = ttk.Entry(form, textvariable=self.name)
        self.name_entry.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 14))
        ttk.Label(form, text="目标时长（秒）", style="Paper.TLabel").grid(row=2, column=0, sticky="w")
        ttk.Label(form, text="画幅", style="Paper.TLabel").grid(row=2, column=1, sticky="w", padx=(16, 0))
        self.duration_entry = ttk.Spinbox(form, from_=1, to=self.settings.limits.max_project_seconds, increment=15, textvariable=self.seconds, width=10)
        self.duration_entry.grid(row=3, column=0, sticky="ew", pady=(6, 12))
        self.aspect_entry = ttk.Combobox(form, textvariable=self.aspect, values=list(ASPECTS), state="readonly", width=15)
        self.aspect_entry.grid(row=3, column=1, sticky="ew", padx=(16, 0), pady=(6, 12))
        self.controls.extend([self.name_entry, self.duration_entry, self.aspect_entry])
        modes = ttk.Frame(editor_panel, style="Paper.TFrame")
        modes.grid(row=1, column=0, sticky="ew", pady=(0, 14))
        for column, (title, value) in enumerate((("漫画图片 + 运镜", True), ("按分镜生成动态镜头", False))):
            button = tk.Radiobutton(modes, text=title, variable=self.static_only, value=value, background="white", activebackground="white", foreground=COLORS["ink"], anchor="w", padx=0, highlightthickness=0)
            button.grid(row=0, column=column, sticky="w", padx=(0, 12))
            self.controls.append(button)
        toolbar = ttk.Frame(editor_panel, style="Paper.TFrame")
        toolbar.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        ttk.Label(toolbar, text="剧本正文", style="Section.TLabel").pack(side="left")
        for title, handler in (("导入文件", self.import_script), ("粘贴文本", self.paste), ("载入示例", self.load_example)):
            button = ttk.Button(toolbar, text=title, command=handler)
            button.pack(side="right", padx=(6, 0))
            self.controls.append(button)
        ttk.Label(editor_panel, text="支持 TXT、Markdown、Word（.docx）", style="PaperMuted.TLabel").grid(row=3, column=0, sticky="w", pady=(0, 8))
        text_frame = tk.Frame(editor_panel, background="white", highlightbackground=COLORS["line"], highlightcolor=COLORS["accent"], highlightthickness=1)
        text_frame.grid(row=4, column=0, sticky="nsew")
        text_frame.rowconfigure(0, weight=1)
        text_frame.columnconfigure(0, weight=1)
        self.editor = tk.Text(text_frame, undo=True, wrap="word", font=("Microsoft YaHei UI", 11), foreground=COLORS["ink"], background="white", insertbackground=COLORS["ink"], selectbackground="#D9E7FD", selectforeground=COLORS["ink"], relief="flat", padx=14, pady=12, spacing1=3, spacing3=5, width=35, height=10)
        self.editor.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(text_frame, orient="vertical", command=self.editor.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.editor.configure(yscrollcommand=scroll.set)
        self.placeholder = tk.Label(self.editor, text="在这里粘贴你的剧本……\n\n也可以点击“导入文件”，选择本地剧本文档。", justify="left", anchor="nw", font=("Microsoft YaHei UI", 11), background="white", foreground=COLORS["muted"], wraplength=350)
        self.placeholder.bind("<Button-1>", lambda event: self._focus_editor())
        self.editor.bind("<<Modified>>", self._modified)
        self.editor.bind("<FocusIn>", lambda event: self.placeholder.place_forget())
        self.editor.bind("<FocusOut>", lambda event: self._placeholder())
        note = ttk.Frame(editor_panel, style="Paper.TFrame")
        note.grid(row=5, column=0, sticky="ew", pady=(8, 0))
        ttk.Label(note, text="实际时长会随配音调整", style="PaperMuted.TLabel").pack(side="left")
        self.count_label = ttk.Label(note, textvariable=self.count, style="PaperMuted.TLabel")
        self.count_label.pack(side="right")

        side = ttk.Frame(body, style="Paper.TFrame", padding=18, width=312)
        side.grid(row=0, column=1, sticky="nsew")
        side.columnconfigure(0, weight=1)
        side.rowconfigure(5, weight=1)
        ttk.Label(side, text="制作进度", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self.status_label = ttk.Label(side, textvariable=self.status, style="Section.TLabel", wraplength=265)
        self.status_label.grid(row=1, column=0, sticky="w", pady=(16, 8))
        self.detail_label = ttk.Label(side, textvariable=self.detail, style="PaperMuted.TLabel", wraplength=265, justify="left")
        self.detail_label.grid(row=2, column=0, sticky="ew")
        self.progress = ttk.Progressbar(side, mode="indeterminate", length=260)
        self.progress.grid(row=3, column=0, sticky="ew", pady=(14, 16))
        self.progress.grid_remove()
        ttk.Label(side, text="进度记录", style="PaperMuted.TLabel").grid(row=4, column=0, sticky="w", pady=(0, 6))
        self.log = tk.Text(side, wrap="word", font=("Microsoft YaHei UI", 9), background="#F7F9FC", foreground=COLORS["muted"], borderwidth=0, padx=10, pady=8, state="disabled", width=28, height=6, spacing3=4)
        self.log.grid(row=5, column=0, sticky="nsew")
        self.plan_button = ttk.Button(side, text="查看分镜", command=self.view_plan)
        self.plan_button.grid(row=6, column=0, sticky="ew", pady=(12, 6))
        self.video_button = ttk.Button(side, text="打开成片", command=lambda: self.open_path(self.project.output_path if self.project else ""))
        self.video_button.grid(row=7, column=0, sticky="ew", pady=(0, 6))
        self.render_button = ttk.Button(side, text="从当前分镜制作", command=lambda: self.start("render"))
        self.render_button.grid(row=8, column=0, sticky="ew", pady=(0, 12))
        ttk.Label(side, text="最近项目", style="PaperMuted.TLabel").grid(row=9, column=0, sticky="w", pady=(0, 6))
        self.history_entry = ttk.Combobox(side, textvariable=self.history, state="readonly", width=27)
        self.history_entry.grid(row=10, column=0, sticky="ew")
        self.history_entry.bind("<<ComboboxSelected>>", self.select_project)
        self.controls.append(self.history_entry)

        footer = ttk.Frame(w, padding=(24, 14, 24, 18))
        footer.grid(row=2, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, text="生成分镜与配音使用你已配置的阿里 API。", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        self.make_button = ttk.Button(footer, text="一键制作", style="Primary.TButton", command=lambda: self.start("make"))
        self.make_button.grid(row=0, column=3, rowspan=2, padx=(12, 0))
        self.only_plan_button = ttk.Button(footer, text="只生成分镜", command=lambda: self.start("plan"))
        self.only_plan_button.grid(row=0, column=2, rowspan=2, padx=(8, 0))
        self.stop_button = ttk.Button(footer, text="停止", command=self.stop)
        self.stop_button.grid(row=0, column=1, rowspan=2, padx=(8, 0))
        self.retry_panel = ttk.Frame(footer)
        self.retry_panel.grid(row=1, column=0, sticky="w", pady=(5, 0))
        self.failed_check = tk.Checkbutton(self.retry_panel, text="重试已失败步骤", variable=self.retry_failed, background=COLORS["background"], activebackground=COLORS["background"], foreground=COLORS["muted"], padx=0, highlightthickness=0)
        self.failed_check.pack(side="left")
        self.unknown_check = tk.Checkbutton(self.retry_panel, text="重试未知结果（可能再次计费）", variable=self.retry_unknown, background=COLORS["background"], activebackground=COLORS["background"], foreground=COLORS["muted"], padx=0, highlightthickness=0)
        self.unknown_check.pack(side="left", padx=(10, 0))
        self.controls.extend([self.failed_check, self.unknown_check])
        self._placeholder()

    def _focus_editor(self):
        self.placeholder.place_forget()
        self.editor.focus_set()

    def _placeholder(self):
        if not self.editor.get("1.0", "end-1c"):
            self.placeholder.place(x=14, y=12)
        else:
            self.placeholder.place_forget()

    def _modified(self, event=None):
        if self.editor.edit_modified():
            self.editor.edit_modified(False)
            self._input_changed()

    def _input_changed(self, *args):
        length = len(self.editor.get("1.0", "end-1c"))
        self.count.set(f"{length:,} / 50,000 字")
        self.count_label.configure(foreground=COLORS["error"] if length > MAX_STORY_CHARACTERS else COLORS["muted"])
        self._placeholder()
        self._update_actions()
        if self.autosave:
            self.window.after_cancel(self.autosave)
        self.autosave = self.window.after(700, self._save_draft)

    def _save_draft(self):
        if self.autosave:
            self.window.after_cancel(self.autosave)
        self.autosave = None
        try:
            write_json(self.workspace.directory / "draft.json", {"name": self.name.get(), "story": self.editor.get("1.0", "end-1c"), "seconds": self.seconds.get(), "aspect": self.aspect.get(), "static_only": self.static_only.get(), "project_id": self.project.project_id if self.project else ""})
        except OSError as exc:
            self._append_log("草稿保存失败：" + safe_error(exc))

    def _load_draft(self):
        try:
            draft = read_json(self.workspace.directory / "draft.json")
            self.name.set(draft.get("name", "我的漫剧"))
            self.seconds.set(str(draft.get("seconds", "30")))
            self.aspect.set(draft.get("aspect") if draft.get("aspect") in ASPECTS else "竖屏 9:16")
            self.static_only.set(bool(draft.get("static_only", True)))
            self.editor.insert("1.0", str(draft.get("story", ""))[:MAX_STORY_CHARACTERS])
            self.project = next((p for p in self.workspace.history() if p.project_id == draft.get("project_id")), None)
            if self.project:
                self.status.set(self.project.stage)
                self.detail.set(self.project.last_error or f"已恢复项目：{self.project.name}")
        except (OSError, ValueError, TypeError):
            pass

    def _replace_story(self, text, name=None):
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", text)
        self.editor.edit_reset()
        if name:
            self.name.set(name[:80])
        self._input_changed()

    def import_script(self):
        if self.busy:
            return
        filename = filedialog.askopenfilename(parent=self.window, title="选择剧本文件", filetypes=[("剧本文档", "*.txt *.md *.docx"), ("文本", "*.txt"), ("Markdown", "*.md"), ("Word 文档", "*.docx")])
        if filename:
            try:
                path = Path(filename)
                text = read_script(path)
                if self.editor.get("1.0", "end-1c").strip() and not messagebox.askyesno("替换正文", "导入文件会替换当前输入的正文，是否继续？", parent=self.window):
                    return
                self._replace_story(text, path.stem)
                self.status.set("剧本已导入")
                self.detail.set("检查项目名称和时长，即可开始制作。")
            except Exception as exc:
                messagebox.showerror("导入失败", safe_error(exc), parent=self.window)

    def paste(self):
        if self.busy:
            return
        try:
            text = self.window.clipboard_get()
            if not text:
                raise AgentError("剪贴板没有文本")
            selected = len(self.editor.get("sel.first", "sel.last")) if self.editor.tag_ranges("sel") else 0
            if len(self.editor.get("1.0", "end-1c")) - selected + len(text) > MAX_STORY_CHARACTERS:
                raise AgentError("粘贴后超过 5 万字，请分段制作")
            if self.editor.tag_ranges("sel"):
                self.editor.delete("sel.first", "sel.last")
            self.editor.insert("insert", text)
            self._focus_editor()
        except (tk.TclError, AgentError) as exc:
            messagebox.showinfo("粘贴文本", "剪贴板没有可用文本" if isinstance(exc, tk.TclError) else str(exc), parent=self.window)

    def load_example(self):
        if self.busy:
            return
        if self.editor.get("1.0", "end-1c").strip() and not messagebox.askyesno("载入示例", "示例会替换当前正文，是否继续？", parent=self.window):
            return
        try:
            self._replace_story(read_script(self.root / "examples/story.txt"), "雨夜来信")
            self.seconds.set("15")
            self.status.set("示例已载入")
            self.detail.set("这是虚构示例故事，可编辑后开始制作。")
        except Exception as exc:
            messagebox.showerror("无法载入示例", safe_error(exc), parent=self.window)

    def _refresh_history(self):
        self.projects = self.workspace.history()
        labels = [f"{p.name[:16]} · {p.stage} · {p.project_id[-6:]}" for p in self.projects]
        self.history_entry.configure(values=labels)
        index = next((i for i, p in enumerate(self.projects) if self.project and p.project_id == self.project.project_id), None)
        self.history.set(labels[index] if index is not None else "选择项目继续制作")

    def select_project(self, event=None):
        index = self.history_entry.current()
        if self.busy or not 0 <= index < len(self.projects):
            return
        if self.editor.get("1.0", "end-1c").strip() and not messagebox.askyesno("切换项目", "切换会替换输入区正文，是否继续？", parent=self.window):
            self._refresh_history()
            return
        try:
            project = self.projects[index]
            text = read_script(Path(project.story_file))
            self.project = project
            self._replace_story(text, project.name)
            self.seconds.set(f"{project.seconds:g}")
            self.aspect.set(next(k for k, v in ASPECTS.items() if v == project.aspect))
            self.static_only.set(project.static_only)
            self.retry_failed.set(False)
            self.retry_unknown.set(False)
            self.status.set(project.stage)
            self.detail.set(project.last_error or "已恢复项目；已完成素材会复用。")
            self._update_actions()
        except Exception as exc:
            messagebox.showerror("无法恢复项目", safe_error(exc), parent=self.window)

    def _matches_project(self):
        try:
            return self.project and self.project.fingerprint == digest([self.name.get().strip(), self.editor.get("1.0", "end-1c").strip(), float(self.seconds.get()), ASPECTS[self.aspect.get()]])
        except (ValueError, KeyError):
            return False

    def _update_actions(self):
        text = self.editor.get("1.0", "end-1c").strip()
        can_start = not self.busy and bool(text) and len(text) <= MAX_STORY_CHARACTERS
        for button in (self.make_button, self.only_plan_button):
            button.configure(state="normal" if can_start else "disabled")
        self.stop_button.configure(state="normal" if self.busy and self.worker and self.worker.action != "doctor" else "disabled")
        has_plan = self.project and self.project.plan_path and Path(self.project.plan_path).is_file()
        has_video = self.project and self.project.output_path and Path(self.project.output_path).is_file()
        self.plan_button.configure(state="normal" if has_plan else "disabled")
        self.video_button.configure(state="normal" if has_video else "disabled")
        self.render_button.configure(state="normal" if has_plan and not self.busy and self._matches_project() else "disabled")

    def _set_busy(self, busy):
        self.busy = busy
        for control in self.controls:
            normal = "readonly" if control in (self.aspect_entry, self.history_entry) else "normal"
            control.configure(state="disabled" if busy else normal)
        self.editor.configure(state="disabled" if busy else "normal")
        if busy:
            self.progress.grid()
            self.progress.start(15)
        else:
            self.progress.stop()
            self.progress.grid_remove()
        self._update_actions()

    def start(self, action):
        if self.busy:
            return
        try:
            project = None
            if action != "doctor":
                self.settings = Settings.load(self.root)
                try:
                    seconds = float(self.seconds.get())
                except ValueError as exc:
                    raise AgentError("目标时长需填写数字，例如 30") from exc
                project = self.workspace.prepare(self.name.get(), self.editor.get("1.0", "end-1c"), seconds, ASPECTS[self.aspect.get()], self.static_only.get(), self.settings, self.project)
                if action == "render" and not project.plan_path:
                    raise AgentError("正文或参数已变化，请先重新生成分镜")
                self.project = project
                self._save_draft()
            self.worker = self.worker_factory(self.workspace, project, action, lambda kind, value: self.events.put((kind, value)), retry_failed=self.retry_failed.get(), retry_unknown=self.retry_unknown.get())
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.configure(state="disabled")
            self.detail.set("当前步骤完成后会自动继续，已完成素材会复用。")
            self.status_label.configure(foreground=COLORS["ink"])
            self._set_busy(True)
            threading.Thread(target=self.worker.run, name="comic-desktop-worker", daemon=True).start()
        except Exception as exc:
            messagebox.showerror("无法开始", safe_error(exc), parent=self.window)

    def stop(self):
        if self.worker and self.busy:
            self.worker.cancel()
            self.stop_button.configure(state="disabled")
            self.status.set("已请求停止")
            self.detail.set("停止后续任务，等待当前任务完成；已完成素材会保留。")

    def _append_log(self, message):
        match = re.match(r"\[(.+?)\] (image|tts|video|clip|export) (.+)", message)
        if match:
            status, kind, identifier = match.groups()
            names = {"image": "画面", "tts": "配音", "video": "动态镜头", "clip": "镜头剪辑", "export": "成片导出"}
            message = f"{names[kind]} · {identifier} · {status}"
            if not self.close_when_done and self.busy and self.worker and not self.worker.cancelled.is_set():
                self.status.set({"image": "正在生成画面和配音", "tts": "正在生成画面和配音", "video": "正在生成动态镜头", "clip": "正在剪辑镜头", "export": "正在合成成片"}[kind])
        self.log.configure(state="normal")
        self.log.insert("end", message + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > 300:
            self.log.delete("1.0", "80.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _checked(self, value):
        report = value.get("report") or {}
        issues = []
        if not report.get("comfyui", {}).get("reachable"):
            issues.append("ComfyUI 未连接：先启动你的 ComfyUI。")
        api = report.get("aliyun", {})
        if not api.get("configuration_valid"):
            issues.extend(api.get("errors") or ["请填写本机 config.json 和 .env 的 API 配置。"])
        if not api.get("voices_configured"):
            issues.append("尚未配置角色音色。")
        for name, data in report.get("workflows", {}).items():
            if not data.get("compatible"):
                issues.append(("图片" if name == "image" else "视频") + "工作流未就绪。")
        media = report.get("media", {})
        if not all(media.get(k) for k in ("subtitle_filter", "h264_encoder", "font_file_exists")):
            issues.append("剪辑工具或中文字体未就绪。")
        text = "\n".join(issues) if issues else "接口配置、ComfyUI、工作流和剪辑工具已就绪。\n检查不会调用付费模型，账号权限由真实调用验证。"
        self.status.set("环境已就绪" if value["ok"] else "环境需要处理")
        self.detail.set(text[:110] + ("…详见进度记录" if len(text) > 110 else ""))
        self._append_log(text)

    def _drain_events(self):
        self.poll_timer = None
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "phase":
                    if not self.worker or not self.worker.cancelled.is_set():
                        self.status.set(value)
                    self._append_log(value)
                elif kind == "log":
                    self._append_log(value)
                elif kind == "plan":
                    self.detail.set(f"分镜已生成：{value['shots']} 个镜头，{value['dialogue']} 句台词。")
                    self._update_actions()
                elif kind == "checked":
                    self._checked(value)
                elif kind == "complete":
                    self.status.set("分镜就绪" if value.get("plan_only") else "制作完成")
                    self.detail.set("可查看分镜，再点击从当前分镜制作。" if value.get("plan_only") else f"成片约 {value.get('duration', 0):g} 秒，点击打开成片播放。")
                    self.status_label.configure(foreground=COLORS["success"])
                elif kind in ("failed", "stopped"):
                    self.status.set("已停止" if kind == "stopped" else "制作未完成")
                    error = value or "已完成素材保留，可继续制作。"
                    self.detail.set(error[:110] + ("…详见进度记录" if len(error) > 110 else ""))
                    self.status_label.configure(foreground=COLORS["error"] if kind == "failed" else COLORS["muted"])
                    if value:
                        self._append_log(value)
                elif kind == "finished":
                    self._set_busy(False)
                    self._save_draft()
                    self._refresh_history()
                    if self.close_when_done:
                        self._shutdown()
                        return
        except queue.Empty:
            pass
        self.poll_timer = self.window.after(120, self._drain_events)

    def view_plan(self):
        if not self.project or not self.project.plan_path:
            return
        try:
            plan = Plan.model_validate(read_json(Path(self.project.plan_path)))
            dialog = tk.Toplevel(self.window)
            dialog.title("查看分镜 · " + plan.title)
            dialog.geometry("800x650")
            dialog.minsize(600, 420)
            dialog.transient(self.window)
            frame = ttk.Frame(dialog, padding=18)
            frame.pack(fill="both", expand=True)
            frame.rowconfigure(0, weight=1)
            frame.columnconfigure(0, weight=1)
            text = tk.Text(frame, wrap="word", font=("Microsoft YaHei UI", 11), padx=12, pady=12, spacing3=8, relief="flat")
            text.grid(row=0, column=0, sticky="nsew")
            scroll = ttk.Scrollbar(frame, command=text.yview)
            scroll.grid(row=0, column=1, sticky="ns")
            text.configure(yscrollcommand=scroll.set)
            text.insert("1.0", plan_summary(plan))
            text.configure(state="disabled")
            buttons = ttk.Frame(frame)
            buttons.grid(row=1, column=0, columnspan=2, sticky="e", pady=(12, 0))
            ttk.Button(buttons, text="打开原始分镜文件", command=lambda: self.open_path(self.project.plan_path)).pack(side="left", padx=(0, 8))
            ttk.Button(buttons, text="关闭", command=dialog.destroy).pack(side="left")
            dialog.bind("<Escape>", lambda event: dialog.destroy())
        except Exception as exc:
            messagebox.showerror("无法查看分镜", safe_error(exc), parent=self.window)

    def open_path(self, value):
        try:
            path = Path(value)
            if not value or not path.exists():
                raise AgentError("文件还未生成，或已被移动")
            os.startfile(str(path.resolve()))
        except Exception as exc:
            messagebox.showerror("无法打开文件", safe_error(exc), parent=self.window)

    def _close(self):
        self._save_draft()
        if self.busy:
            if not messagebox.askyesno("制作正在进行", "关闭窗口会停止后续任务，已提交的任务完成后程序退出。是否关闭？", parent=self.window):
                return
            self.close_when_done = True
            self.stop()
            self.window.withdraw()
        else:
            self._shutdown()

    def _shutdown(self):
        for timer in (self.autosave, self.poll_timer):
            if timer:
                self.window.after_cancel(timer)
        self.autosave, self.poll_timer = None, None
        self.window.destroy()


def launch(root):
    window = tk.Tk()
    window.withdraw()
    try:
        with WorkspaceLock(Path(root) / "data/gui.lock"):
            app = ComicWindow(window, Path(root))
            window.deiconify()
            window.mainloop()
        return 0
    except Exception as exc:
        messagebox.showerror("漫剧窗口无法启动", safe_error(exc), parent=window)
        window.destroy()
        return 1


def main():
    parser = argparse.ArgumentParser(description="漫剧制作窗口")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args()
    return launch(args.root.resolve())


if __name__ == "__main__":
    raise SystemExit(main())
