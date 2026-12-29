from __future__ import annotations

from rivulet.desktop.chat_rendering import render_markdown


def test_markdown_supports_common_blocks_and_escapes_untrusted_content():
    source = """# 标题

- 第一项
> 引用

| 名称 | 数值 |
| --- | --- |
| a | 1 |

`inline` [safe](https://example.com/a?q=1) [bad](file:///secret)
![remote](https://evil.example/image.png)
<script>alert('x')</script>

```python
print('<raw>')
```

$$x^2$$
"""
    html, codes = render_markdown(source)
    assert "<h1>标题</h1>" in html
    assert "<ul>" in html and "<blockquote>" in html and "<table" in html
    assert 'href="https://example.com/a?q=1"' in html
    assert "file:///secret" in html and 'href="file:' not in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<img" not in html and "evil.example" in html
    assert codes == ["print('<raw>')"]
    assert "$$x^2$$" in html


def test_message_view_keeps_raw_copy_and_never_opens_link_automatically(monkeypatch):
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QPushButton
    from PySide6.QtCore import QUrl
    from rivulet.desktop.windows.message_view import MessageView

    app = QApplication.instance() or QApplication([])
    opened = []
    monkeypatch.setattr("rivulet.desktop.windows.message_view.QDesktopServices.openUrl",
                        lambda url: opened.append(url.toString()))
    source = "# 标题\n<script>x</script>\n```py\nprint(1)\n```\n[link](https://example.com)"
    view = MessageView(source)
    view.show()
    app.processEvents()
    assert view.source == source
    assert "print(1)" in view.browser.toPlainText()
    assert not opened
    view._open_link(QUrl("file:///secret"))
    assert not opened
    view._open_link(QUrl("https://example.com"))
    assert opened == ["https://example.com"]
    button = view.findChildren(QPushButton)[0]
    button.click()
    assert QApplication.clipboard().text() == "print(1)"
    view.close()


def test_message_view_only_shows_code_controls_when_needed():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from rivulet.desktop.windows.message_view import MessageView

    app = QApplication.instance() or QApplication([])
    view = MessageView("正文")
    view.show()
    app.processEvents()
    assert view._code_toolbar.isHidden()
    assert view.browser.document().documentMargin() == 0
    view.set_content("```python\nprint(1)\n```")
    app.processEvents()
    assert not view._code_toolbar.isHidden()
    view.set_content("正在生成", streaming=True)
    app.processEvents()
    assert view._code_toolbar.isHidden()
    view.close()
