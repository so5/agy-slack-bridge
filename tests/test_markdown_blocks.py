import bridge

TABLE = "| 名前 | 値 |\n|---|---|\n| あ | **1** |\n| い | [x](http://e) |"


def test_table_detection_ignores_code_fences():
    assert bridge._has_gfm_table("前置き\n\n" + TABLE + "\n\n後ろ")
    assert not bridge._has_gfm_table("```\n" + TABLE + "\n```")
    assert not bridge._has_gfm_table("普通の文章 | パイプ | だけ")


def test_short_reply_is_one_group_unchanged():
    text = "前置き\n\n" + TABLE
    assert bridge._split_gfm(text) == [text]


def test_long_reply_splits_between_units_not_inside_a_table():
    big = "\n".join(f"| r{i} | {'x' * 20} |" for i in range(40))
    table = "| a | b |\n|---|---|\n" + big
    text = "para\n" + table + "\nafter"
    groups = bridge._split_gfm(text, limit=400)
    assert len(groups) > 1 and all(len(g) <= 400 for g in groups)
    # every group that holds table rows also holds the header
    for g in groups:
        if "| r" in g:
            assert "| a | b |\n|---|---|" in g
    rows = [ln for g in groups for ln in g.split("\n") if ln.startswith("| r")]
    assert rows == [f"| r{i} | {'x' * 20} |" for i in range(40)]


def test_small_table_is_never_cut():
    filler = "\n".join(f"line {i}" for i in range(60))
    text = filler + "\n" + TABLE + "\n" + filler
    for g in bridge._split_gfm(text, limit=300):
        has = [ln for ln in g.split("\n") if ln.startswith("|")]
        assert has == [] or len(has) == 4


def test_oversized_fence_is_reopened():
    code = "```\n" + "\n".join(f"c{i}" for i in range(100)) + "\n```"
    groups = bridge._split_gfm(code, limit=100)
    assert len(groups) > 1 and all(g.startswith("```") and g.endswith("```") for g in groups)


def test_posts_without_markdown_are_unchanged():
    assert bridge._reply_posts("t", None, None, "") == [("t", None)]
    assert bridge._reply_posts("t", [{"x": 1}], None, "") == [("t", [{"x": 1}])]


def test_posts_with_markdown_blocks_and_notices():
    posts = bridge._reply_posts("fallback", None, [TABLE], ":x: エラー")
    assert len(posts) == 1
    text, blocks = posts[0]
    assert text == "fallback"
    assert blocks[0] == {"type": "markdown", "text": TABLE}
    assert blocks[1]["type"] == "section" and ":x: エラー" in blocks[1]["text"]["text"]


def test_several_posts_keep_buttons_on_the_last():
    buttons = [{"type": "markdown", "text": "B"}, {"type": "actions", "elements": []}]
    posts = bridge._reply_posts("fb", buttons, ["A", "B"], "")
    assert posts[0][1] == [{"type": "markdown", "text": "A"}]
    assert posts[1][1] == buttons and posts[1][0]


def test_buttons_follow_markdown_base_blocks():
    err = {"tool_name": "run_command", "parameters": {"CommandLine": "ls"},
           "message": "permission check failed: user denied permission to run command:\nls"}
    base = bridge._markdown_last_blocks(TABLE, ":warning: x")
    blocks = bridge._build_reply_blocks("ignored", [err], "rid", base_blocks=base)
    assert blocks[0]["type"] == "markdown" and blocks[0]["text"] == TABLE
    assert blocks[1]["type"] == "section"
    assert any(b["type"] == "actions" for b in blocks)
