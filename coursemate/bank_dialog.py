"""本地题库导入预览。原文件只读，用户确认后一次写入。"""
import json
import string
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .answer.cache import AnswerCache
from .answer.import_bank import FIELDS, mapping_for, preview, read_file


def choose_bank(app):
    path = filedialog.askopenfilename(parent=app.root, title="选择本地题库",
                                      filetypes=[("题库文件", "*.xlsx *.csv *.tsv *.json *.txt"), ("所有文件", "*.*")])
    if not path:
        return
    try:
        tables = {name: rows for name, rows in read_file(path).items() if rows}
        if not tables:
            raise ValueError("文件中没有可预览的数据行")
        cache = AnswerCache(app._cache_db())
    except Exception as exc:
        messagebox.showerror("无法读取题库", str(exc), parent=app.root)
        return
    win = tk.Toplevel(app.root)
    win.title("题库导入预览")
    win.geometry("850x490")
    win.transient(app.root)
    win.grab_set()
    bar = ttk.Frame(win, padding=6)
    bar.pack(fill="x")
    sheet = ttk.Combobox(bar, values=list(tables), state="readonly")
    sheet.current(0)
    sheet.pack(side="left")
    status = tk.StringVar()
    ttk.Label(win, textvariable=status).pack(anchor="w", padx=8)
    body = ttk.Frame(win)
    body.pack(fill="both", expand=True)
    view = ttk.Treeview(body, columns=("state","stem","opts","answer"), show="headings", selectmode="browse")
    for col, name, width in zip(view["columns"], ("检查结果","题干","选项","答案"), (130,260,230,100)):
        view.heading(col, text=name)
        view.column(col, width=width)
    scroll = ttk.Scrollbar(body, command=view.yview)
    view.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    view.pack(fill="both", expand=True)
    mappings, entries, states = {}, [], []

    def headers():
        return list(dict.fromkeys(k for row in tables[sheet.get()] for k in row))

    def show(*_):
        nonlocal entries, states
        rows = tables[sheet.get()]
        if sheet.get() not in mappings:
            mappings[sheet.get()] = mapping_for(headers())
        mapping = mappings[sheet.get()]
        entries, states = preview(rows, mapping, cache)
        view.delete(*view.get_children())
        for i,(row,entry,state) in enumerate(zip(rows,entries,states)):
            opts = (" ｜ ".join(f"{o.key}. {o.text}" for o in entry[0].options) if entry else
                    str(row.get(mapping.get("选项"), "")) or " ｜ ".join(str(row.get(mapping[k],"")) for k in string.ascii_uppercase if k in mapping))
            view.insert("", "end", iid=str(i), values=(state, row.get(mapping.get("题干"),""), opts, row.get(mapping.get("答案"),"")))
        status.set(f"共 {len(rows)} 条，可导入 {states.count('可导入')} 条。双击可修改当前行；有问题和重复的行会跳过。")

    def editor(title):
        dialog = tk.Toplevel(win)
        dialog.title(title)
        dialog.transient(win)
        dialog.grab_set()
        return dialog

    def map_fields():
        dialog = editor("选择字段对应的文件列")
        mapping = mappings[sheet.get()]
        fields = list(FIELDS) + list(string.ascii_uppercase)
        field = ttk.Combobox(dialog, values=fields, state="readonly")
        field.current(0)
        field.pack(padx=12, pady=4)
        new_column = "＋在预览中新建空列"
        column = ttk.Combobox(dialog, values=[""]+headers()+[new_column], state="readonly")
        column.pack(padx=12, pady=4)
        field.bind("<<ComboboxSelected>>", lambda _: column.set(mapping.get(field.get(),"")))
        column.set(mapping.get(field.get(),""))
        def assign():
            target = column.get()
            if target == new_column:
                target = field.get()
                for row in tables[sheet.get()]:
                    row.setdefault(target,"")
                column.configure(values=[""]+headers()+[new_column])
                column.set(target)
            mapping[field.get()] = target
            show()
        ttk.Button(dialog,text="应用此字段",command=assign).pack()
        ttk.Button(dialog,text="完成",command=dialog.destroy).pack(pady=5)
        dialog.wait_window()
        win.grab_set()

    def correct(*_):
        if not view.selection():
            return
        i = int(view.selection()[0])
        row = tables[sheet.get()][i]
        dialog = editor("修正预览行")
        keys = headers()
        field = ttk.Combobox(dialog,values=keys,state="readonly")
        field.pack(fill="x")
        field.current(0)
        value = tk.Text(dialog,width=60,height=6,wrap="word")
        value.pack()
        def load(*_):
            v = row.get(field.get(),"")
            value.delete("1.0","end")
            value.insert("1.0",json.dumps(v,ensure_ascii=False) if isinstance(v,(dict,list)) else str(v))
        def save():
            v = value.get("1.0","end-1c")
            if isinstance(row.get(field.get()), (list,dict)):
                try:
                    v = json.loads(v)
                except ValueError as exc:
                    messagebox.showerror("JSON 格式错误",str(exc),parent=dialog)
                    return
            row[field.get()] = v
            show()
            dialog.destroy()
        field.bind("<<ComboboxSelected>>",load)
        load()
        ttk.Button(dialog,text="保存此字段",command=save).pack()
        dialog.wait_window()
        win.grab_set()

    def commit():
        accepted = [entry for entry,state in zip(entries,states) if state=="可导入"]
        if not accepted:
            return
        try:
            count = cache.import_answers(accepted)
        except Exception as exc:
            messagebox.showerror("导入失败",str(exc),parent=win)
            return
        messagebox.showinfo("题库导入",f"已导入 {count} 条用户提供的答案。",parent=win)
        win.destroy()

    sheet.bind("<<ComboboxSelected>>",show)
    view.bind("<Double-1>",correct)
    ttk.Button(bar,text="字段映射",command=map_fields).pack(side="left",padx=4)
    ttk.Button(bar,text="修正选中行",command=correct).pack(side="left")
    ttk.Button(bar,text="导入当前表可用行",command=commit).pack(side="right")
    try:
        show()
        win.wait_window()
    finally:
        cache.close()
        app._refresh_cache_stat()
