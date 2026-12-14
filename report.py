"""Read-only camera reports and explicit repair plans."""
import csv
import json
import logging
import sqlite3
import time
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from download import Clip, Ledger
from exports import Index, normalized, scan


def audits(folder):
    latest = {}
    for path in sorted(folder.glob("*.jsonl")):
        with path.open(encoding="utf-8-sig", errors="replace") as stream:
            for number, line in enumerate(stream, 1):
                try:
                    row = json.loads(line)
                    key = date.fromisoformat(row["date"]), row["camera"]
                    if not isinstance(key[1], str) or not key[1]:
                        raise ValueError()
                    total = row["cloud_total"]
                    if total is not None and (type(total) is not int or total < 0):
                        raise ValueError()
                    latest[key] = row
                except (KeyError, ValueError, TypeError):
                    logging.warning("跳过无效报告行 %s #%d", path.name, number)
    return latest


def collect_report(args, database, root):
    if args.date and (args.start_date or args.end_date):
        raise ValueError("--date 不能和日期范围同时使用")
    first, last = args.date or args.start_date or date.min, args.date or args.end_date or date.max
    if first > last:
        raise ValueError("开始日期不能晚于结束日期")
    names = [] if args.camera.strip() == "all" else list(dict.fromkeys(
        name.strip() for name in args.camera.split(",")))
    history = audits(database.parent / "reports")
    records = defaultdict(list)
    if not database.is_file():
        raise ValueError(f"找不到状态数据库 {database}")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        for row in db.execute("SELECT * FROM recordings WHERE date BETWEEN ? AND ?",
                              (first.isoformat(), last.isoformat())):
            records[date.fromisoformat(row["date"]), row["camera_name"]].append(row)
        keys = {k for k in set(history) | set(records) if first <= k[0] <= last}
        unknown = [n for n in names if n not in {camera for _, camera in keys}]
        if unknown:
            raise ValueError("所选日期内没有记录的摄像头 " + ", ".join(unknown))
        keys = sorted((k for k in keys if not names or k[1] in names),
                      key=lambda k: (k[0], names.index(k[1]) if names else k[1]))
        index = None
        if keys and not args.db_only:
            root = root.resolve(strict=True)
            days = {day for day, _ in keys}
            logging.info("核对本地录像，扫描 %d 个录像日期", len(days))
            previous = scan(root, days)
            time.sleep(1)
            index = Index(scan(root, days), previous)
        disk = Counter((start.date(), name) for path, (name, start, _) in index.parsed.items()
                       if path in index.stable) if index is not None else None
        result = []
        for day, camera in keys:
            key = day, camera
            audit = history.get(key, {})
            total = audit.get("cloud_total")
            counts = Counter()
            accepted = set()
            for record in records[key]:
                state = record["verification_status"]
                if index is not None:
                    clip = Clip(camera, datetime.fromisoformat(record["start_time"]),
                                datetime.fromisoformat(record["end_time"]))
                    matches, ambiguous = Ledger.resolve_on(db, root, clip, index)
                    if ambiguous:
                        state = "review"
                    elif matches:
                        path = matches[0]
                        if (path not in index.stable or path in accepted or
                                (state == "passed" and record["file_size"] != index.sizes[path])):
                            state = "review"
                        elif state != "passed" and record["download_status"] == "submitted":
                            state = "pending"
                        else:
                            accepted.add(path)
                            state = "passed"
                    elif state == "passed":
                        state = "missing"
                counts[state] += 1
            verified = counts["passed"]
            failed, review = counts["failed"], counts["review"]
            known = len(records[key])
            conflict = total is not None and known > total
            complete = (audit.get("complete") is True and total == known == verified
                        and total is not None and not audit.get("error"))
            status = ("完成" if complete else "数量冲突" if conflict else "总数未知"
                      if total is None else "待复核" if verified == total else "未完成")
            result.append(dict(day=day, camera=camera, total=total, verified=verified,
                               local=disk[day, normalized(camera)] if disk is not None else None,
                               remaining=None if total is None or conflict else total-verified,
                               failed=failed, review=review, missing=counts["missing"],
                               pending=known-verified-failed-review-counts["missing"],
                               unseen=None if total is None or conflict else total-known,
                               rate=percent(verified, total, complete) if not conflict else "-",
                               status=status, complete=complete))
    return result


def percent(count, total, complete):
    if total is None or (not total and not complete):
        return "-"
    return f"{100*count/total:.1f}%" if total else "100.0%"


FIELDS = dict(day="日期", camera="摄像头", total="云端", local="本地", verified="已核验", remaining="剩余",
              failed="失败", review="待确认", missing="文件缺失", pending="待核验",
              unseen="未登记", rate="完成率", status="状态")


def show(rows, csv_path=None):
    columns = list(FIELDS)
    data = [[str(row[k]) if row[k] is not None else "-" for k in columns] for row in rows]
    table = [list(FIELDS.values()), *data]
    width = lambda s: sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)
    widths = [max(map(width, col)) for col in zip(*table)]
    for row in table:
        print("  ".join(s + " "*(w-width(s)) for s, w in zip(row, widths)).rstrip())
    print(f"共 {len(rows)} 项，完成 {sum(r['complete'] for r in rows)} 项，已核验 {sum(r['verified'] for r in rows)} 条")
    valid = [r for r in rows if r["remaining"] is not None]
    if valid:
        total = sum(r["total"] for r in valid)
        done = sum(r["verified"] for r in valid)
        print(f"可计算的 {len(valid)} 项合计，云端 {total} 条，剩余 {total-done} 条，"
              f"完成率 {percent(done, total, all(r['complete'] for r in valid))}")
    if len(valid) < len(rows):
        print("总数未知或冲突的项目未计入云端合计。")
    if csv_path:
        with csv_path.open("x", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(FIELDS.values())
            for row in data:
                if row[1].lstrip().startswith(("=", "+", "-", "@")):
                    row[1] = "'" + row[1]
                writer.writerow(row)
        print(f"已导出 {csv_path.resolve()}")


def report(args, database, root):
    if not args.dry_run and not args.repair:
        raise ValueError("补下载请同时指定 --repair --execute")
    if args.repair and args.db_only:
        raise ValueError("补下载需要本地文件核对，不能使用 --db-only")
    rows = collect_report(args, database, root)
    if args.incomplete or args.repair:
        rows = [r for r in rows if not r["complete"]]
    show(rows, args.csv)
    if not args.repair or not rows:
        return []
    plan = defaultdict(list)
    for row in rows:
        plan[row["day"]].append(row["camera"])
    if args.dry_run:
        print("仅预览补下载计划，增加 --execute 后执行。")
        return []
    return [(day, cameras, False) for day, cameras in plan.items()]
