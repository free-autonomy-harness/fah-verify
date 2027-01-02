"""Регрессия context-only чанков/батчей diff в meta-review.

Живой инцидент: PR с новым большим файлом и изменённым большим файлом
(ровно 2 hunk'а: маленькая вставка сверху и изменение в середине) уходит в
blob-fallback, полный base-vs-head diff изменённого файла больше
MAX_DIFF_CHARS и режется на батчи по строкам. Разрез по мягкому лимиту
CHUNK_MAX_CHARS попадал внутрь hunk'а так, что батч (и чанк) состоял только
из контекстных строк с пересчитанным ``@@``: ревьюер не видел ни одной
строки +/- файла, заявленного в манифесте, и реджектил фрагмент.

Здесь фиксируем:
- воспроизведение дефекта: synthetic diff, похожий по форме на инцидент,
  до фикса давал батч без +/- строк;
- после фикса каждый батч/чанк, покрывающий изменённый файл, содержит +/-
  строки;
- покрытие полное: все строки исходного unified diff входят в батчи ровно
  один раз, счётчики/старты ``@@`` честные;
- single-call путь (малый diff) и fail-closed oversized-путь не меняются.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import meta_review  # noqa: E402


_CHANGE_PREFIXES = ("+", "-")


def _changed_lines(section: str) -> list[str]:
    """Фактические +/- строки секции (без file-header ``---``/``+++``)."""
    out: list[str] = []
    for line in section.splitlines():
        if line.startswith(("+++", "---", "@@", "diff --git ")):
            continue
        if line[:1] in _CHANGE_PREFIXES:
            out.append(line)
    return out


def _unified_diff_lines(
    base_text: str, head_text: str, path: str = "f.txt"
) -> list[str]:
    """Unified diff base-vs-head с file-header'ом (как строит meta_review)."""
    return [f"diff --git a/{path} b/{path}"] + list(
        difflib.unified_diff(
            meta_review._split_content_lines(base_text),
            meta_review._split_content_lines(head_text),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            lineterm="",
        )
    )


def _big_context_line(tag: str, size: int = 35_000) -> str:
    """Строка-контекст, раздувающая hunk почти до CHUNK_MAX_CHARS."""
    return tag + "z" * size


def _site_like_texts() -> tuple[str, str]:
    """Пара base/head как у большого html с двумя раздельными hunk'ами.

    hunk 1 — маленькая вставка (+2) в начале файла;
    hunk 2 — замена 4 строк на 4 в середине, окружённая огромными
    контекстными строками (каждая ~35K, близко к CHUNK_MAX_CHARS).
    """
    base = [f"<div>base line {i:03d} " + "x" * 40 for i in range(1, 61)]
    # Раздуваем контекст в пределах 3 строк до/после будущего изменения
    # (base-строки 47..49 и 54..56, индексы 46..48 и 53..55): в unified diff
    # они попадут в hunk 2 как обычные контекстные строки по ~35K символов.
    for idx in (46, 47, 48):
        base[idx] = _big_context_line("ctxB")
    for idx in (53, 54, 55):
        base[idx] = _big_context_line("ctxA")
    head = list(base)
    # hunk 1: вставка CSS-строк после второй строки (+2 строки сверху).
    head[2:2] = ["  .a { color: red; }", "  .b { color: blue; }"]
    # hunk 2: замена 4 строк (base 50..53 = индексы 49..52) на 4 новых;
    # после вставки +2 сверху это head-индексы 51..54.
    for k in range(4):
        head[51 + k] = f'<meta name="changed-{k}" content="new">'
    return "\n".join(base) + "\n", "\n".join(head) + "\n"


class _FakeGH:
    """Минимальный GitHub-клиент для blob-fallback сценария."""

    def __init__(
        self,
        *,
        files: list[str],
        diff: str,
        statuses: dict[str, str],
        missing_patch: set[str],
        blob_texts: dict[str, str],
        head_blob_texts: dict[str, str],
    ) -> None:
        self.files = files
        self.diff = diff
        self.statuses = statuses
        self.missing_patch = missing_patch
        self.blob_texts = blob_texts
        self.head_blob_texts = head_blob_texts
        self.head_sha = "a" * 40
        self.base_sha = "b" * 40
        self.check_runs: list[dict] = []
        self.comments: list[str] = []

    def get_pull(self, repo: str, number: int) -> dict:
        return {
            "number": number,
            "state": "open",
            "merged": False,
            "title": "site update",
            "body": "diff",
            "labels": [],
            "head": {
                "sha": self.head_sha,
                "ref": "harness/issue-42-1717171717",
                "repo": {"full_name": "example/site-data"},
            },
            "base": {
                "sha": self.base_sha,
                "ref": "main",
                "repo": {"full_name": "example/site-data"},
            },
            "changed_files": len(self.files),
        }

    def get_pull_files(self, repo: str, number: int) -> list[dict]:
        out: list[dict] = []
        for name in self.files:
            item: dict = {"filename": name, "status": self.statuses.get(name, "modified")}
            if name not in self.missing_patch:
                item["patch"] = "@@ -1 +1 @@\n+patch"
            out.append(item)
        return out

    def get_pull_diff(self, repo: str, number: int) -> str:
        return self.diff

    def get_blob_text(self, repo: str, path: str, ref: str) -> str:
        if ref == self.head_sha:
            if path in self.head_blob_texts:
                return self.head_blob_texts[path]
            raise meta_review.ReviewError(f"no head blob for {path}")
        if path in self.blob_texts:
            return self.blob_texts[path]
        raise meta_review.ReviewError(f"no base blob for {path}")

    def get_blob_text_by_sha(self, repo: str, path: str, sha: str) -> str:
        return self.blob_texts[path]

    def get_file_text(self, repo: str, path: str, ref: str) -> str:
        return json.dumps({"version": "test", "lessons": []})

    def get_issue(self, repo: str, number: int) -> dict:
        return {"title": "task", "body": "body"}

    def get_check_runs(self, repo: str, head_sha: str, *, page: int = 1, per_page: int = 100) -> dict:
        return {"total_count": 0, "check_runs": []}

    def create_check_run(
        self,
        repo: str,
        head_sha: str,
        *,
        conclusion: str,
        title: str,
        summary: str,
        details_url: str = "",
    ) -> dict:
        self.check_runs.append({"conclusion": conclusion, "title": title, "summary": summary})
        return {}

    def comment(self, repo: str, number: int, body: str) -> None:
        self.comments.append(body)


class ModifiedDiffBatchesChangeAwareTest(unittest.TestCase):
    """_modified_diff_batches не выпускает context-only батчи."""

    def test_repro_site_shaped_batches_all_have_changes(self) -> None:
        base_text, head_text = _site_like_texts()
        unified = _unified_diff_lines(base_text, head_text, path="index.html")
        # Полный diff действительно больше MAX_DIFF_CHARS — именно этот
        # порог включает батчинг в _modified_file_sections.
        self.assertGreater(
            sum(len(line) + 1 for line in unified), meta_review.MAX_DIFF_CHARS
        )
        batches = meta_review._modified_diff_batches(unified)
        self.assertIsNotNone(batches)
        assert batches is not None
        self.assertGreater(len(batches), 1)
        # Каждый батч — самостоятельный фрагмент с изменениями: ни одного
        # context-only батча (до фикса здесь были батчи без +/- строк).
        for index, batch in enumerate(batches, start=1):
            with self.subTest(batch=index):
                changed = _changed_lines(batch)
                self.assertTrue(
                    changed,
                    "батч без +/- строк не даёт проверить изменение файла",
                )
                # И в каждом батче есть контекст/изменение именно index.html.
                self.assertIn("diff --git a/index.html b/index.html", batch)
        # Полное покрытие: все строки тела исходного diff ровно один раз.
        self.assertEqual(
            _batch_body_lines(batches),
            [line for line in unified[3:] if not line.startswith("@@")],
        )

    def test_repro_plan_chunks_every_chunk_has_changes_for_modified_file(self) -> None:
        base_text, head_text = _site_like_texts()
        sections, complete = meta_review._modified_file_sections(
            "index.html", base_text, head_text
        )
        self.assertTrue(complete)
        self.assertGreater(len(sections), 1)
        # Жёсткий предел MAX_DIFF_CHARS соблюдён; мягкий CHUNK_MAX_CHARS в
        # этом synthetic-случае может быть превышен: контекстная строка hunk'а
        # ~35K, и запрет context-only батчей вынуждает держать её вместе с
        # изменением.
        self.assertTrue(
            all(
                len(section) <= meta_review.MAX_DIFF_CHARS
                for section in sections
            )
        )
        for index, section in enumerate(sections, start=1):
            with self.subTest(section=index):
                self.assertTrue(
                    _changed_lines(section),
                    f"секция {index} содержит только контекст",
                )
        # force_full-план (blob-fallback путь) раздаёт чанки с изменениями.
        chunks = meta_review.plan_diff_chunks(
            "\n".join(sections),
            truncated=True,
            force_full=True,
            max_chunks=meta_review.MAX_FORCED_CHUNKS,
        )
        self.assertIsNotNone(chunks)
        assert chunks is not None
        for chunk in chunks:
            with self.subTest(chunk=chunk.index):
                self.assertIn("index.html", chunk.files)
                self.assertTrue(
                    _changed_lines(chunk.text),
                    f"чанк {chunk.index}/{chunk.total} без +/- строк",
                )

    def test_batches_cover_all_lines_and_keep_honest_headers(self) -> None:
        base_text, head_text = _site_like_texts()
        unified = _unified_diff_lines(base_text, head_text, path="index.html")
        batches = meta_review._modified_diff_batches(unified)
        self.assertIsNotNone(batches)
        assert batches is not None
        _assert_honest_batched_headers(self, unified, batches)

    def test_over_limit_batches_still_fail_closed(self) -> None:
        base_text, head_text = _site_like_texts()
        unified = _unified_diff_lines(base_text, head_text, path="index.html")
        self.assertIsNone(
            meta_review._modified_diff_batches(unified, max_batches=1)
        )


class BlobFallbackCorpusCoverageTest(unittest.TestCase):
    """Сквозной blob-fallback: чанки покрывают изменённый файл с +/-."""

    def test_site_flow_chunks_complete_and_change_bearing(self) -> None:
        base_text, head_text = _site_like_texts()
        # Новый большой .md файл, чтобы raw diff превысил MAX_DIFF_CHARS.
        md_path = "2027-01/2027-01-01.md"
        md_section = (
            f"diff --git a/{md_path} b/{md_path}\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            f"+++ b/{md_path}\n"
            "@@ -0,0 +1,2 @@\n"
            "+# Хроника\n"
            "+запись\n"
        )
        # raw-секция index.html огромна (> MAX_DIFF_CHARS), как в инциденте:
        # prepare_diff усекает raw diff, а blob-fallback заменяет её
        # синтезированными батчами.
        raw_index = (
            "diff --git a/index.html b/index.html\n"
            "--- a/index.html\n"
            "+++ b/index.html\n"
            "@@ -1,2 +1,2 @@\n"
            "-" + "a" * 250_000 + "\n"
            "-tail-base\n"
            "+" + "b" * 250_000 + "\n"
            "+tail-head\n"
        )
        raw = md_section + raw_index
        # raw diff усечён: секции index.html нет patch, но blob'ы доступны.
        gh = _FakeGH(
            files=[md_path, "index.html"],
            diff=raw,
            statuses={md_path: "added", "index.html": "modified"},
            missing_patch={"index.html"},
            blob_texts={"index.html": base_text},
            head_blob_texts={"index.html": head_text},
        )
        prompts: list[str] = []
        env = {k: v for k, v in os.environ.items()}
        env.pop("REVIEW_HARNESS2_ENABLED", None)
        env["REVIEW_HARNESS2_ENABLED"] = "0"
        with mock.patch.dict(os.environ, env, clear=True):
            result = meta_review.review_pull(
                gh,
                repo="example/site-data",
                pr_number=9,
                review_api_key="secret",
                llm=lambda api_key, *, prompt, model="", **kwargs: (
                    prompts.append(prompt)
                    or json.dumps({"verdict": "approve", "reasons": ["ок"]})
                ),
            )
        self.assertIs(result["diff_truncated"], True)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["conclusion"], "success")
        self.assertEqual(result["blob_fallback_files"], ["index.html"])
        self.assertIs(result["content_complete"], True)
        self.assertGreater(result["chunks"], 1)
        self.assertEqual(result["chunks"], len(prompts))
        # Каждый prompt, в diff-блоке которого есть секция index.html, обязан
        # содержать и +/- строки этого файла: context-only фрагмент запрещён.
        index_prompts = [p for p in prompts if "index.html" in _diff_block(p)]
        self.assertTrue(index_prompts)
        for prompt in index_prompts:
            body = _diff_block(prompt)
            self.assertTrue(
                _changed_lines(body),
                "prompt чанка с изменённым файлом не содержит +/- строк",
            )
        joined = "\n".join(prompts)
        self.assertIn('name="changed-0"', joined)
        self.assertIn(".a { color: red; }", joined)


class SingleCallAndOversizedContractTest(unittest.TestCase):
    """Малый diff (single-call) и oversized fail-closed не изменились."""

    def test_small_diff_is_not_chunked(self) -> None:
        diff = (
            "diff --git a/a.py b/a.py\n"
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -1 +1 @@\n-old\n+new\n"
        )
        self.assertIsNone(meta_review.plan_diff_chunks(diff))
        self.assertLess(len(diff), meta_review.CHUNK_THRESHOLD_CHARS)

    def test_oversized_single_line_stays_incomplete(self) -> None:
        line = "z" * (meta_review.MAX_DIFF_CHARS + 1)
        sections, complete = meta_review._modified_file_sections(
            "docs/minified.js", line, line.replace("z", "y")
        )
        self.assertFalse(complete)
        self.assertEqual(len(sections), 1)
        self.assertIn("file too large for patch", sections[0])

    def test_plan_beyond_max_chunks_without_force_full_is_none(self) -> None:
        blocks = "".join(
            f"diff --git a/f{i}.py b/f{i}.py\n"
            "--- a/f{i}.py\n"
            f"+++ b/f{i}.py\n"
            "@@ -1 +1 @@\n-old\n+new\n"
            for i in range(10)
        )
        # Каждая секция меньше max_chars, но их больше max_chunks.
        self.assertIsNone(
            meta_review.plan_diff_chunks(
                blocks,
                threshold=10,
                max_chars=len(blocks),
                max_chunks=2,
            )
        )


# --------------------------------------------------------------- helpers


def _batch_body_lines(batches: list[str]) -> list[str]:
    out: list[str] = []
    for batch in batches:
        lines = batch.splitlines()
        # Тело после последнего file-header (``+++``).
        try:
            start = max(i for i, l in enumerate(lines) if l.startswith("+++"))
        except ValueError:
            continue
        for line in lines[start + 1 :]:
            if line.startswith("@@"):
                continue
            out.append(line)
    return out


def _diff_block(prompt: str) -> str:
    """Вырезать блок diff из prompt'а между маркерами начала/конца."""
    match = re.search(r"```diff\n(.*?)```", prompt, re.S)
    if match:
        return match.group(1)
    return prompt


def _assert_honest_batched_headers(
    testcase: unittest.TestCase, unified: list[str], batches: list[str]
) -> None:
    """Счётчики и старты ``@@`` батчей сходятся с обходом исходного diff."""
    expected: list[tuple[int, int, str]] = []
    old_pos = new_pos = 0
    started = False
    for line in unified:
        match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if match:
            started = True
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            old_pos = int(match.group(1)) + (0 if old_count else 1)
            new_pos = int(match.group(3)) + (0 if new_count else 1)
            continue
        if not started:
            continue
        expected.append((old_pos, new_pos, line))
        if line.startswith("\\"):
            continue
        if line.startswith("-") or line.startswith(" "):
            old_pos += 1
        if line.startswith("+") or line.startswith(" "):
            new_pos += 1
    cursor = 0
    for batch in batches:
        lines = batch.splitlines()
        segments: list[tuple[tuple[int, ...], list[str]]] = []
        declared: tuple[int, ...] | None = None
        body: list[str] | None = None
        for line in lines:
            match = re.match(r"^@@ -(\d+),(\d+) \+(\d+),(\d+) @@", line)
            if match:
                if declared is not None and body is not None:
                    segments.append((declared, body))
                declared = tuple(int(g) for g in match.groups())
                body = []
            elif body is not None:
                body.append(line)
        if declared is not None and body is not None:
            segments.append((declared, body))
        testcase.assertTrue(segments)
        for (old_start, old_count, new_start, new_count), seg_lines in segments:
            first_old, first_new = expected[cursor][0], expected[cursor][1]
            seen_old = seen_new = 0
            for line in seg_lines:
                exp_old, exp_new, exp_line = expected[cursor]
                testcase.assertEqual(line, exp_line)
                cursor += 1
                if line.startswith("\\"):
                    continue
                if line.startswith("-") or line.startswith(" "):
                    seen_old += 1
                if line.startswith("+") or line.startswith(" "):
                    seen_new += 1
            testcase.assertEqual(old_count, seen_old)
            testcase.assertEqual(new_count, seen_new)
            testcase.assertEqual(
                old_start, first_old if seen_old else max(first_old - 1, 0)
            )
            testcase.assertEqual(
                new_start, first_new if seen_new else max(first_new - 1, 0)
            )
    testcase.assertEqual(cursor, len(expected))


if __name__ == "__main__":
    unittest.main()
