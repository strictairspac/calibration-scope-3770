from .measurements import coverage, day, integer


def apply(command, payload, records, policy, context):
    row = next((row for row in records if row["id"] == payload.get("id")), None)
    if not row or payload.get("ticket") != row.get("ticket"):
        raise ValueError("证书号与实验室服务线不匹配")
    revision = row.get("revision", 1)
    if type(payload.get("revision")) is not int or payload["revision"] != revision:
        raise ValueError("证书修订已变化")
    reason = payload.get("reason")
    if not isinstance(reason, str) or not 4 <= len(reason.strip()) <= 160:
        raise ValueError("填写复核缘由")
    updated = {**row, "revision": revision + 1, "revision_note": reason.strip()}
    if command in ("pause_certificate", "resume_certificate"):
        pause = command == "pause_certificate"
        if row.get("paused") == pause:
            raise ValueError("证书已处于该状态")
        if not pause and day(payload.get("verified_on")) > day(row["until"]):
            raise ValueError("到期证书不能恢复")
        updated["paused"] = pause
    elif command == "amend_scope":
        patch = payload.get("scope")
        if not isinstance(patch, dict) or not patch or patch.keys() - {"bands", "unit", "until", "uncertainty"}:
            raise ValueError("证书更正范围无效")
        updated.update(patch)
        day(updated["until"])
        integer(updated["uncertainty"], 1, 100000)
    else:
        raise ValueError("不支持该证书操作")
    covered = [[str(span.start), str(span.stop)] for span in coverage(updated)]
    return {"changes": [updated], "response": {"id": row["id"], "revision": updated["revision"], "ticket": row["ticket"],
            "paused": updated["paused"], "scope": covered, "reason": reason.strip()}}
