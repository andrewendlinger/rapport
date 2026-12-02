import json
import threading

import pytest
from conftest import old_actions, write

from rapport_core import config as config_mod
from rapport_core.build import build
from rapport_core.feedback import (Store, blocks_with_quote, describe, format_items, locate, make_item, quote_in,
                                   update_fields)
from rapport_core.util import RapportError, read_state

SRC = "## Summary\n\nThe cache key changed, so every request missed once.\n\nSecond paragraph here.\n"


def setup(report):
    d = report(SRC)
    res = build(d)
    para = next(k for k, v in res.blocks.items() if v["src"].startswith("The cache key"))
    return d, res.config, res.blocks, para


def test_make_item_validation(report):
    d, cfg, blocks, para = setup(report)
    t = {"kind": "text", "blocks": [para], "quote": "every request missed once"}
    item = make_item({"target": t, "actions": ["discuss"]}, cfg, blocks, 1)
    assert item["target"]["lines"] == [3, 3] and item["target"]["heading_path"] == ["Summary"]
    assert item["action_labels"]["discuss"]["label"] == "Discuss"
    with pytest.raises(RapportError, match="unknown action"):
        make_item({"target": t, "actions": ["nope"]}, cfg, blocks, 1)
    with pytest.raises(RapportError, match="pick an action or write a comment"):
        make_item({"target": t}, cfg, blocks, 1)
    with pytest.raises(RapportError, match="block not found"):
        make_item({"target": {"kind": "text", "blocks": ["zzz"], "quote": "not in the report"}, "comment": "c"},
                  cfg, blocks, 1)
    with pytest.raises(RapportError, match="target must be a dict"):
        make_item({"target": "x", "comment": "c"}, cfg, blocks, 1)
    with pytest.raises(RapportError, match="actions must be a list"):
        make_item({"target": t, "actions": "discuss"}, cfg, blocks, 1)


def test_required_comment(report, isolated_home):
    (isolated_home / "proj").mkdir(parents=True, exist_ok=True)
    (isolated_home / "proj/rapport.toml").write_text(
        '[[modules.feedback.actions]]\nid = "why"\nlabel = "Why?"\ncomment = "required"\ninstruction = "Explain."\n')
    d, cfg, blocks, para = setup(report)
    with pytest.raises(RapportError, match="needs a comment"):
        make_item({"target": {"kind": "block", "blocks": [para]}, "actions": ["why"]}, cfg, blocks, 1)


def test_store_lifecycle_and_dedupe(report):
    d, cfg, blocks, para = setup(report)
    s = Store(d)
    fields = make_item({"target": {"kind": "text", "blocks": [para], "quote": "missed once"},
                        "actions": ["delete"]}, cfg, blocks, 1)
    a = s.add(fields)
    again = s.add(fields)
    assert again["id"] == a["id"] and again["duplicate"]
    assert len(s.items()) == 1
    s.update(a["id"], {"comment": "really"})
    _, version = s.resolve([a["id"]], "removed it")
    item = s.items()[0]
    assert item["status"] == "resolved" and item["resolution"] == {**item["resolution"], "note": "removed it",
                                                                   "version": version} and version == 2
    with pytest.raises(RapportError, match="not open: FB-1"):
        s.resolve([a["id"]], "again")
    assert read_state(d)["version"] == 2              # a refused resolve bumps nothing
    s.reopen([a["id"]])
    assert s.items()[0]["status"] == "open" and "resolution" not in s.items()[0]
    s.delete(a["id"])
    assert s.items() == []


def test_the_same_words_twice_in_a_line_are_two_items(report):
    d = report("We ran the scan before the fix.\n")
    res = build(d)
    para = next(iter(res.blocks))
    s = Store(d)

    def flag(prefix, suffix):
        t = {"kind": "text", "blocks": [para], "quote": "the", "prefix": prefix, "suffix": suffix}
        return s.add(make_item({"target": t, "actions": ["delete"]}, res.config, res.blocks, 1))

    first, second = flag("We ran ", " scan before the fix."), flag("We ran the scan before ", " fix.")
    assert first["id"] != second["id"] and not second.get("duplicate")
    assert flag("We ran ", " scan before the fix.")["duplicate"]      # the same selection again
    out = format_items(describe(s.items(), res.config, "We ran the scan before the fix.\n"),
                       "report.md", "We ran the scan before the fix.\n", 1)
    assert "which: \"…We ran ⟦the⟧ scan before the fix.…\"" in out
    assert "which: \"…We ran the scan before ⟦the⟧ fix.…\"" in out


def test_concurrent_adds_get_unique_ids(report):
    d, cfg, blocks, para = setup(report)
    s = Store(d)

    def add(i):
        s.add({"target": {"kind": "report"}, "actions": [], "comment": f"c{i}"})
    threads = [threading.Thread(target=add, args=(i,)) for i in range(40)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    ids = [i["id"] for i in s.items()]
    assert len(ids) == 40 == len(set(ids))


def test_parallel_resolves_of_one_pass_share_its_version(report):
    """An agent resolves items with parallel tool calls: one pass, one version, and a note each.
    Deciding outside the store's lock would let several of them raise it."""
    d, cfg, blocks, para = setup(report)
    s = Store(d)
    ids = [s.add({"target": {"kind": "report"}, "actions": [], "comment": f"c{i}"})["id"] for i in range(40)]
    threads = [threading.Thread(target=s.resolve, args=([i], f"fixed {i}")) for i in ids]
    [t.start() for t in threads]
    [t.join() for t in threads]
    state = read_state(d)
    assert state["version"] == 2
    assert sorted((h["version"], h["note"]) for h in state["history"]) == sorted((2, f"fixed {i}") for i in ids)
    assert {i["resolution"]["version"] for i in s.items()} == {2}


def test_a_version_is_one_pass_of_the_agent(report):
    """The first resolve after anything the reader did raises the version; the rest of the
    pass share it. The agent's own replies don't end a pass."""
    d, cfg, blocks, para = setup(report)
    s = Store(d)

    def item(comment="c"):
        return s.add(make_item({"target": {"kind": "report"}, "comment": comment}, cfg, blocks, 1))["id"]

    a, b, c, d1, d2, e, f, g, h, q = (item() for _ in range(10))
    assert [s.resolve([a], "one")[1], s.resolve([b], "two")[1]] == [2, 2]       # no pass yet (an old store): new
    s.reply(c, "agent", "Which one?")
    s.reply(q, "agent", "Shall I?")
    assert s.resolve([c], "three")[1] == 2                                      # an agent reply is no reader activity
    reader_actions = [lambda: item(), lambda: s.update(d1, {"comment": "really"}), lambda: s.delete(d2),
                      lambda: s.reply(s.reply(e, "agent", "Sure?")["id"], "reader", "Yes."),
                      lambda: s.close(q),
                      lambda: s.reopen([a])]
    versions = []
    for act, target in zip(reader_actions, [f, d1, g, e, h, a]):
        act()
        versions.append(s.resolve([target], "fixed")[1])
    assert versions == [3, 4, 5, 6, 7, 8]
    notes = [(h["version"], h["note"]) for h in read_state(d)["history"]]
    assert notes[:3] == [(2, "one"), (2, "two"), (2, "three")] and notes[3:] == [(v, "fixed") for v in range(3, 9)]


def test_quotes_with_code_and_emphasis_marks_are_found():
    src = "Set `max_paragraph_words` to *zero*, or edit ~/.config/rapport/config.toml."
    for quote in ("max_paragraph_words to zero", "edit ~/.config/rapport/config.toml"):
        assert quote_in(quote, src), quote
        assert blocks_with_quote(quote, {"p-1": {"src": src}}) == ["p-1"], quote
    assert not quote_in("something else entirely", src)


def test_locate_statuses():
    t = {"src": "The cache key changed.", "lines": [3, 3]}
    assert locate(t, "a\n\nThe cache key changed.\n") == ([3, 3], "exact")
    assert locate(t, "new\n\nx\n\nThe cache key changed.\n") == ([5, 5], "moved")
    multi = {"src": "line one\nline two", "lines": [1, 2]}
    assert locate(multi, "x\nline   one\nline two\n")[1] == "moved"          # whitespace-insensitive
    assert locate(t, "a\n\nThe cache key has changed.\n") == ([3, 3], "fuzzy")
    assert locate(t, "something else entirely\n")[1] == "stale"


def test_cli_output_for_agents(report, isolated_home):
    write(isolated_home / "proj/rapport.toml", old_actions())       # AI slop, which asks for a rule
    d, cfg, blocks, para = setup(report)
    s = Store(d)
    s.add(make_item({"target": {"kind": "text", "blocks": [para], "quote": "every request missed once"},
                     "actions": ["slop"], "comment": "too generic"}, cfg, blocks, 1))
    s.add(make_item({"target": {"kind": "report"}, "comment": "add a timeline"}, cfg, blocks, 1))
    # the agent edits above the passage: the item must follow it
    (d / "report.md").write_text("## Summary\n\nInserted.\n\n" + SRC.split("\n\n", 1)[1], encoding="utf-8")
    cfg2, _ = config_mod.load_for_report(d)
    src = (d / "report.md").read_text()
    out = format_items(describe(s.items(), cfg2, src), "report.md", src, 1)
    assert "FB-1 · AI slop · Summary · report.md:5 · (moved since the comment)" in out
    assert "do: Rewrite this in plain, concise" in out
    assert "comment: too generic" in out and "learn: after fixing: distil the pattern" in out \
        and "Only on a yes" in out and "--approved" in out
    assert "│    5  The cache key changed" in out
    assert out.index("FB-2") > out.index("FB-1") and "whole report" in out


def test_multi_block_selection_is_located_per_block(report):
    d = report("Para one ends here.\n\n::: collapse Steps\n1. first\n2. second\n:::\n")
    res = build(d)
    para = next(k for k, v in res.blocks.items() if v["module"] == "paragraph")
    lst = next(k for k, v in res.blocks.items() if v["module"] == "list")
    item = make_item({"target": {"kind": "text", "blocks": [para, lst], "quote": "ends here. Steps first second"},
                      "actions": ["discuss"]}, res.config, res.blocks, 1)
    src = (d / "report.md").read_text()
    assert locate(item["target"], src) == ([1, 5], "exact")
    (d / "report.md").write_text("New first line.\n\n" + src, encoding="utf-8")
    assert locate(item["target"], (d / "report.md").read_text()) == ([3, 7], "moved")
    out = describe([{**item, "id": "FB-1", "status": "open"}], res.config, (d / "report.md").read_text())
    assert out[0]["located"]["quote_found"] is True


# ── regressions from the review ────────────────────────────────────────────── #
def test_locate_matches_whole_lines_nearest_the_old_position():
    src = "### Results\n\nintro\n\n## Results\n\nbody\n"
    assert locate({"src": "## Results", "lines": [5, 5]}, src) == ([5, 5], "exact")
    twice = "TBD\n\nmiddle\n\nTBD\n"
    assert locate({"src": "TBD", "lines": [5, 5]}, twice) == ([5, 5], "exact")
    assert locate({"src": "TBD", "lines": [5, 5]}, "new\n" + twice) == ([6, 6], "moved")


def test_locate_ignores_markup_changes():
    t = {"src": "Some **bold** claim here.", "lines": [1, 1]}
    assert locate(t, "x\n\nSome _bold_ claim here.\n") == ([3, 3], "moved")


def test_stale_block_id_is_recovered_by_quote(report):
    d, cfg, blocks, para = setup(report)
    item = make_item({"target": {"kind": "text", "blocks": ["paragraph-000000"], "quote": "every request missed"},
                      "comment": "which deploy?"}, cfg, blocks, 1)
    assert item["target"]["blocks"] == [para]


def test_region_is_kept_and_shown(report):
    d, cfg, blocks, para = setup(report)
    item = make_item({"target": {"kind": "block", "blocks": [para], "region": "After"}, "comment": "c"}, cfg, blocks, 1)
    assert item["target"]["region"] == "After"
    src = (d / "report.md").read_text()
    out = format_items(describe([{**item, "id": "FB-1", "status": "open"}], cfg, src), "report.md", src, 1)
    assert "in “After”" in out


def test_titles_in_params_count_as_quoted_text(report):
    d = report('::: callout {title = "Breaking change"}\nThe key changed.\n:::\n')
    res = build(d)
    callout = next(k for k, v in res.blocks.items() if v["module"] == "callout")
    para = next(k for k, v in res.blocks.items() if v["module"] == "paragraph")
    item = make_item({"target": {"kind": "text", "blocks": [callout, para], "quote": "Breaking change The key"},
                      "actions": ["discuss"]}, res.config, res.blocks, 1)
    out = describe([{**item, "id": "FB-1", "status": "open"}], res.config, (d / "report.md").read_text())
    assert out[0]["located"]["quote_found"] is True


def test_patch_cannot_empty_an_item(report):
    d, cfg, blocks, para = setup(report)
    from rapport_core.feedback import check_content
    s = Store(d)
    a = s.add(make_item({"target": {"kind": "report"}, "comment": "c"}, cfg, blocks, 1))
    with pytest.raises(RapportError, match="pick an action or write a comment"):
        s.update(a["id"], {"comment": "", "actions": []},
                 validate=lambda it: check_content(it["actions"], it["comment"], cfg))
    assert s.items()[0]["comment"] == "c"


# ── threads: the agent replies instead of editing ──────────────────────────────── #
def test_a_thread_passes_the_turn(report):
    d, cfg, blocks, para = setup(report)
    s = Store(d)
    a = s.add(make_item({"target": {"kind": "text", "blocks": [para], "quote": "missed once"},
                         "actions": ["discuss"], "comment": "Why once?"}, cfg, blocks, 1), blocks)
    it = s.reply(a["id"], "agent", "Old keys miss once; then they're cached.")
    assert it["status"] == "waiting" and [m["by"] for m in it["thread"]] == ["agent"] and it["thread"][0]["at"]
    it = s.reply(a["id"], "reader", "Say that in the text.", blocks, 1)
    assert it["status"] == "open" and [m["by"] for m in it["thread"]] == ["agent", "reader"]
    assert it["comment"] == "Why once?"                 # the comment opens the thread; it isn't repeated in it
    assert s.resolve([a["id"]], "Said why")[1] == 2
    with pytest.raises(RapportError, match="FB-1 is resolved: nothing to reply to"):
        s.reply(a["id"], "agent", "more")

    b = s.add(make_item({"target": {"kind": "report"}, "comment": "Two reports?"}, cfg, blocks, 1))
    s.reply(b["id"], "agent", "No: one cause, one fix.")
    closed = s.close(b["id"], "Fair.")
    assert closed["status"] == "resolved" and closed["resolution"] == {"by": "reader", "at": closed["resolution"]["at"]}
    assert closed["thread"][-1]["by"] == "reader" and closed["thread"][-1]["text"] == "Fair."
    assert read_state(d)["version"] == 2                # the reader closing a thread is no new version
    with pytest.raises(RapportError, match="already resolved"):
        s.close(b["id"])

    c = s.add(make_item({"target": {"kind": "report"}, "comment": "And the title?"}, cfg, blocks, 1))
    s.reply(c["id"], "agent", "Too long; I'd cut it to four words.")
    assert s.resolve([c["id"]], "Cut the title")[1] == 3        # the agent may edit a waiting item after all


def test_cli_reply_is_short_and_waits_for_the_reader(report, capsys):
    from rapport_core.cli import main
    d, cfg, blocks, para = setup(report)
    s = Store(d)
    s.add(make_item({"target": {"kind": "text", "blocks": [para], "quote": "missed once"},
                     "actions": ["discuss"], "comment": "Why once?"}, cfg, blocks, 1), blocks)
    s.add(make_item({"target": {"kind": "report"}, "comment": "add a timeline"}, cfg, blocks, 1))

    def run(*argv):
        code = main([*argv, "-C", str(d)])
        out = capsys.readouterr()
        return code, out.out + out.err
    out = run("feedback")[1]
    assert "FB-1 · Discuss · REPLY · Summary · report.md:3" in out and "rapport feedback reply <id>" in out
    code, out = run("feedback", "reply", "FB-1", "x" * 601)
    assert code == 2 and "reply too long: 601 characters, at most 600. Cut it to the point" in out
    assert run("feedback", "reply", "FB-1", "  ")[0] == 2
    assert run("feedback", "reply", "FB-1", "Old keys miss once; then they're cached.") == \
        (0, "replied to FB-1: it waits for the reader now\n")
    out = run("feedback")[1]
    assert "\nFB-1" not in out and out.rstrip().endswith("\n\nwaiting for the reader: FB-1")
    assert "1 waiting for the reader" in run("modules", "state", "feedback")[1]
    data = json.loads(run("feedback", "--json")[1])
    assert [i["id"] for i in data["items"]] == ["FB-2"] and data["waiting"] == ["FB-1"]
    one = json.loads(run("feedback", "--all", "--json")[1])["items"][0]
    assert one["status"] == "waiting" and one["reply"] is True and one["thread"][0]["by"] == "agent"
    assert "FB-1 · Discuss · REPLY · Summary · report.md:3 · WAITING for the reader" in run("feedback", "--all")[1]

    s.reply("FB-1", "reader", "Put that in the text.")              # the agent's turn again
    out = run("feedback")[1]
    assert ("  comment: Why once?\n  agent: Old keys miss once; then they're cached.\n"
            "  reader: Put that in the text.\n") in out and "waiting for the reader" not in out
    assert run("feedback", "reply", "FB-2", "Which events?")[0] == 0
    assert run("feedback", "resolve", "FB-2", "--note", "Added a timeline")[0] == 0      # waiting → resolved
    code, out = run("feedback", "reply", "FB-2", "more")
    assert code == 2 and "FB-2 is resolved" in out
    s.close("FB-1")
    assert "FB-1 · Discuss · REPLY · Summary · report.md:3 · RESOLVED by the reader" in run("feedback", "--all")[1]


def test_an_action_no_longer_configured_still_lists(report):
    """A feedback.json from before AI slop left the defaults."""
    d, cfg, blocks, para = setup(report)
    s = Store(d)
    item = make_item({"target": {"kind": "text", "blocks": [para], "quote": "missed once"},
                      "actions": ["delete"], "comment": "too generic"}, cfg, blocks, 1)
    s.add({**item, "actions": ["slop"], "action_labels": {"slop": {"label": "AI slop"}}})
    src = (d / "report.md").read_text()
    described = describe(s.items(), cfg, src)
    out = format_items(described, "report.md", src, 1)
    assert "FB-1 · AI slop (slop: no longer configured) · Summary · report.md:3" in out
    assert "comment: too generic" in out and described[0]["unconfigured"] == ["slop"]
    # the instruction the action had, so the item still says what to do
    assert "  do: Rewrite this in plain, concise, simply worded language that is easy to follow" in out
    # the reader can still edit it; a new unknown action is still refused
    assert update_fields({"actions": ["slop"], "comment": "plainer"}, cfg, keep=["slop"])["actions"] == ["slop"]
    with pytest.raises(RapportError, match="unknown action 'slop'"):
        update_fields({"actions": ["slop"]}, cfg)
