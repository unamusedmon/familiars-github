from __future__ import annotations


def repository(repo_id=1, name="future-repo", owner="zach"):
    return {"id": repo_id, "name": name, "owner": {"login": owner}}


def installation(owner="zach"):
    return {"id": 99, "account": {"login": owner}}


def push_payload(**overrides):
    payload = {
        "ref": "refs/heads/feature",
        "before": "2" * 40,
        "after": "1" * 40,
        "deleted": False,
        "repository": repository(),
        "installation": installation(),
        "head_commit": {
            "id": "1" * 40,
            "author": {"username": "alice", "email": "alice@example.invalid"},
        },
        "pusher": {"name": "alice", "email": "alice@example.invalid"},
        "sender": {"id": 42, "login": "alice"},
    }
    payload.update(overrides)
    return payload


def pull_payload(action="synchronize", merged=False, **overrides):
    payload = {
        "action": action,
        "number": 7,
        "repository": repository(),
        "installation": installation(),
        "pull_request": {
            "number": 7,
            "merged": merged,
            "merge_commit_sha": "3" * 40,
            "user": {"id": 42, "login": "alice"},
            "base": {"sha": "2" * 40, "ref": "main"},
            "head": {"sha": "1" * 40, "ref": "feature"},
        },
        "sender": {"id": 42, "login": "alice"},
    }
    payload.update(overrides)
    return payload
