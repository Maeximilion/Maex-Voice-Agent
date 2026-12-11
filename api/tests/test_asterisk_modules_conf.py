"""deploy/asterisk/conf/: no door into Asterisk but SIP from the access (#1158 V4).

`autoload=yes` loads every module of the build, so the interfaces the AI
telephone does not use stay closed by name: IAX2, DUNDi and ARI are not
loaded, and AMI and the HTTP server, part of the core in Asterisk 22, are
switched off by their files. Measured on the built 22.12.0 image (#1158 V4
PR): with these files only UDP 5060 listens, `manager show settings` reports
both bind addresses disabled, `http show status` "Server Disabled", and the
dialplan keeps every application and function it had, Stasis aside.
"""

import re
from pathlib import Path

CONF = Path(__file__).resolve().parents[2] / "deploy" / "asterisk" / "conf"
ARI = {
    f"res_ari{suffix}.so"
    for suffix in (
        "",
        "_applications",
        "_asterisk",
        "_bridges",
        "_channels",
        "_device_states",
        "_endpoints",
        "_events",
        "_model",
        "_playbacks",
        "_recordings",
        "_sounds",
    )
}


def _settings(name: str) -> dict[str, list[tuple[str, str]]]:
    """Section to (key, value) lines, comments dropped; `=>` reads as `=`."""
    sections: dict[str, list[tuple[str, str]]] = {}
    current = None
    for raw in (CONF / name).read_text(encoding="utf-8").splitlines():
        line = raw.split(";", 1)[0].strip()
        header = re.fullmatch(r"\[([^\]]+)\]", line)
        if header:
            current = sections.setdefault(header.group(1), [])
        elif "=" in line and current is not None:
            key, value = line.replace("=>", "=").split("=", 1)
            current.append((key.strip(), value.strip()))
    return sections


def test_iax2_dundi_and_ari_are_not_loaded():
    lines = _settings("modules.conf")["modules"]
    noload = {value for key, value in lines if key == "noload"}
    assert noload >= {"chan_iax2.so", "pbx_dundi.so", *ARI}
    # Nothing named here is loaded again further down.
    assert not {value for key, value in lines if key in ("load", "preload")} & noload


def test_the_manager_and_the_http_server_are_switched_off():
    for name in ("manager.conf", "http.conf"):
        sections = _settings(name)
        assert sections["general"] == [("enabled", "no")], name
        assert list(sections) == ["general"], name


def test_no_module_the_telephone_needs_is_left_out():
    """The image check runs every module the dialplan, pjsip.conf and the media
    path use (`scripts/asterisk_image_check.sh`); none of them may be noloaded,
    or the call hits a missing module and ends without the team (rule 5)."""
    check = (CONF.parents[2] / "scripts" / "asterisk_image_check.sh").read_text()
    loop = re.search(r"for module in (.*?); do", check, re.S)
    assert loop, "the check has no module loop"
    needed = {f"{name}.so" for name in loop.group(1).split()}
    assert "chan_websocket.so" in needed
    noload = {
        value
        for key, value in _settings("modules.conf")["modules"]
        if key == "noload"
    }
    assert not needed & noload
