
from webui.services import log_service
from webui.services.log_service import tail_log


def test_tail_log_rejects_unknown_log_name():
    result = tail_log("../../secret")
    assert result["ok"] is False
    assert result["lines"] == []


def test_tail_log_bounds_and_masks(monkeypatch, tmp_path):
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(log_service, "_APP_ROOT", tmp_path)
    log_path = tmp_path / "logs" / "subscriber.log"
    secret = "KIS_APP_SECRET=super-secret-value-1234567890"
    log_path.write_text("safe line\n" + secret + "\n<script>alert(1)</script>\n", encoding="utf-8")
    monkeypatch.setattr(log_service, "_ALLOWED_LOGS", {"test": log_service.Path("logs/subscriber.log")})

    result = tail_log("test", max_lines=2, max_bytes=10_000)

    assert result["ok"] is True
    rendered = "\n".join(result["lines"])
    assert "super-secret-value-1234567890" not in rendered
    assert "safe line" not in rendered  # bounded to last 2 lines
    assert "<script>alert(1)</script>" in rendered  # template layer escapes it


def test_safe_log_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(log_service, "_APP_ROOT", tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "runtime").mkdir()
    for name, path in log_service._ALLOWED_LOGS.items():
        (tmp_path / path).write_text(f"{name} line\n")
        assert tail_log(name)["lines"] == [f"{name} line"]

    target = tmp_path / "logs/subscriber.log"
    target.unlink()
    external = tmp_path.parent / (tmp_path.name + "-external")
    external.write_text("external secret")
    target.symlink_to(external)
    assert tail_log()["error"] == "Log unavailable"
    target.unlink()
    private = tmp_path / "private.conf"
    private.write_text("private secret")
    target.symlink_to(private)
    assert tail_log()["error"] == "Log unavailable"
    target.unlink()
    assert tail_log()["ok"] and tail_log()["lines"] == []


def test_rejects_traversal_and_symlink_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(log_service, "_APP_ROOT", tmp_path)
    monkeypatch.setattr(log_service, "_ALLOWED_LOGS", {"test": log_service.Path("logs/../private.conf")})
    assert tail_log("test")["error"] == "Log unavailable"
    monkeypatch.setattr(log_service, "_ALLOWED_LOGS", {"test": log_service.Path("logs/subscriber.log")})
    (tmp_path / "private").mkdir()
    (tmp_path / "private/subscriber.log").write_text("secret")
    (tmp_path / "logs").symlink_to(tmp_path / "private", target_is_directory=True)
    assert tail_log("test")["error"] == "Log unavailable"


def test_byte_limit_and_masking(monkeypatch, tmp_path):
    monkeypatch.setattr(log_service, "_APP_ROOT", tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/subscriber.log").write_text("discard this line\nKIS_APP_SECRET=super-secret-value-1234567890\nlast line\n")
    result = tail_log(max_bytes=60, max_lines=2)
    assert result["ok"]
    assert "discard" not in str(result)
    assert "super-secret-value-1234567890" not in str(result)
    assert result["lines"][-1] == "last line"


def test_replacement_with_symlink_during_open_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(log_service, "_APP_ROOT", tmp_path)
    (tmp_path / "logs").mkdir()
    target = tmp_path / "logs/subscriber.log"
    target.write_text("safe")
    private = tmp_path / "private.conf"
    private.write_text("private secret")
    real_open = log_service.os.open

    def replace_before_open(path, flags, *args, **kwargs):
        if path == "subscriber.log":
            target.unlink()
            target.symlink_to(private)
        return real_open(path, flags, *args, **kwargs)

    # Preserve the platform capability check when wrapping os.open.
    monkeypatch.setattr(log_service.os, "supports_dir_fd", {replace_before_open})
    monkeypatch.setattr(log_service.os, "open", replace_before_open)
    result = tail_log()
    assert result["error"] == "Log unavailable"
    assert result["lines"] == []
