from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "app/static/css/style.css").read_text()
TODAY = (ROOT / "app/templates/workbench/today.html").read_text()

def test_todo_grouped_fold_scroll():
    # 分组折叠：逾期/今日到期两个 details，逾期默认展开
    assert TODAY.count('class="todo-group"') >= 2  # 待办2组 + 停滞2组共用
    assert 'class="todo-scroll"' in TODAY
    assert "待办与协作" in TODAY and "全部任务" in TODAY
    # 限高滚动，不拉长页面
    assert ".today-todo { display:flex; flex-direction:column; max-height:392px;" in CSS
    assert ".todo-scroll { flex:1 1 auto; min-height:0; overflow-y:auto;" in CSS

def test_todo_actions_kept():
    # 完成/延期/编辑功能保留（宏复用两组）
    assert 'action="/today/tasks/{{ t.id }}/complete"' in TODAY
    assert 'action="/tasks/{{ t.id }}/postpone"' in TODAY
    assert 'name="days" value="1"' in TODAY
    assert 'href="/tasks/{{ t.id }}/edit"' in TODAY
    assert "todo_row(t, \"overdue\")" in TODAY and "todo_row(t, \"today\")" in TODAY

def test_todo_compact_density():
    assert ".todo-row { display:flex; align-items:center; gap:8px; padding:5px 2px;" in CSS
    assert "text-overflow:ellipsis" in CSS.split("今日页右侧待办压缩")[1]
    # 协作区紧凑入口
    for href in ["/internal-chat", "/notifications", "/tasks"]:
        assert f'href="{href}"' in TODAY
    assert ".todo-collab a" in CSS

def test_ydisks_animation_no_regression():
    assert "rb-rise" in CSS and "rb-spot" in CSS and "prefers-reduced-motion" in CSS
    assert TODAY.count("data-count=") >= 10  # batch2 dedup: strip only
