"""Skills: procedures the owner gives the agent, with an optional script.

A skill is a folder `skills/<name>/` with:

  SKILL.md    front matter (name, description, and what the script may do)
              and then instructions in plain words, e.g.

                  ---
                  name: weather
                  description: the forecast for a city
                  network: [api.open-meteo.com]
                  timeout: 30
                  ---
                  Use it when I ask about the weather. Input: {"city": "..."}.

  script.py   optional. Reads JSON on stdin, prints its answer on stdout
              (JSON or text).

Where the safety comes from (SPEC decision 52):

  * Instructions reach the planner, so they are trusted like the owner's
    own words. They are written by the owner: by hand, or through a
    `save_skill` the planner writes from the owner's request (the planner
    never sees email content, and the interpreter refuses it inside a loop
    or an "if" over emails).
  * A script runs only after the owner read it and approved it. The approval
    is pinned to a hash of the code and of its permissions, so any change to
    either needs a new approval. A model cannot slip code in later.
  * Data goes in as JSON on stdin, never into a command line, so an email
    can't turn its text into code.
  * What comes out carries the label of what went in (and a "web" label when
    the script may use the network), so a script can't wash email data.
  * A script that may use the network is an action that sends its input to
    the hosts it declared, and the router decides on it like on an email.
  * It runs in a sandbox (agent/sandbox.py): no secrets in its environment,
    a time limit, and, with Docker, no network unless declared.

Built-in skills (agent/builtin_skills/) ship with Hester: they are part of
the code the owner installed, so they count as approved, and their names are
taken. `skills: {builtin: false}` in the config turns them off.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import threading
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

BUILTIN = Path(__file__).parent / "builtin_skills"
SKILL_FILE = "SKILL.md"
SCRIPT_FILE = "script.py"
APPROVED = ".approved.json"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
HOST = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
MAX_DESCRIPTION = 200
MAX_INSTRUCTIONS = 4000
MAX_SCRIPT = 50_000
MAX_HOSTS = 10
ANY_HOST = "*"  # network: ["*"] = any website (e.g. checking a site the owner names)
_NETWORK_CODE = re.compile(r"\b(urllib|http\.client|socket|requests|ftplib|smtplib)\b")
MAX_TIMEOUT = 120
DEFAULT_TIMEOUT = 30
MAX_SKILLS = 50
MAX_CONTEXT = 20_000  # all skills' instructions the planner reads; past it, descriptions only
_lock = threading.Lock()


class SkillError(ValueError):
    pass


def check_name(name: str) -> str:
    if not isinstance(name, str) or not NAME.fullmatch(name.strip()):
        raise SkillError(f"bad skill name: {name!r} (lowercase letters, digits and -, e.g. weather)")
    return name.strip()


def check_hosts(hosts) -> tuple[str, ...]:
    if hosts in (None, "", []):
        return ()
    if isinstance(hosts, str):
        hosts = [hosts]
    if not isinstance(hosts, list) or len(hosts) > MAX_HOSTS:
        raise SkillError(f"network is a list of at most {MAX_HOSTS} host names")
    out = []
    for h in hosts:
        h = str(h).strip().lower()
        if h == ANY_HOST:
            return (ANY_HOST,)  # any website: the owner names it in each request
        if not HOST.fullmatch(h):
            raise SkillError(f"bad host name: {h!r} (a name like api.example.com, no http://, no paths)")
        out.append(h)
    return tuple(sorted(set(out)))


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    instructions: str
    network: tuple[str, ...] = ()
    timeout: int = DEFAULT_TIMEOUT
    script: str | None = None
    builtin: bool = False  # ships with Hester (not part of what an approval covers)

    def digest(self) -> str:
        """What an approval covers: the code and everything it may do."""
        blob = json.dumps({"script": self.script, "network": list(self.network), "timeout": self.timeout},
                          sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def reach(self) -> str:
        if not self.network:
            return "nothing (no network)"
        return "ANY website" if self.network == (ANY_HOST,) else ", ".join(self.network)

    def review_text(self, replacing: "Skill | None" = None) -> str:
        """What the owner reads before approving the script."""
        head = f"Skill: {self.name}\n{self.description}\n\n"
        if replacing is not None:
            changed = [w for w, a, b in (("the code", replacing.script, self.script),
                                         ("what it may reach", replacing.network, self.network),
                                         ("the time limit", replacing.timeout, self.timeout)) if a != b]
            head = (f"⚠️ This CHANGES the existing skill {self.name}: {', '.join(changed) or 'nothing'}"
                    f" (it could reach: {replacing.reach()}).\n\n") + head
        warn = ""
        if not self.network and self.script and _NETWORK_CODE.search(self.script):
            warn = "⚠️ The code uses the network but declares none, so the sandbox will block it.\n"
        return (head + f"It may reach: {self.reach()}\n{warn}Time limit: {self.timeout} s\n\n"
                f"script.py:\n{self.script}")


def _front_matter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        return {}, text
    parts = text.split("\n---", 1)
    if len(parts) != 2:
        raise SkillError("SKILL.md: the front matter has no closing ---")
    meta = yaml.safe_load(parts[0].removeprefix("---")) or {}
    if not isinstance(meta, dict):
        raise SkillError("SKILL.md: the front matter must be key: value lines")
    return meta, parts[1].lstrip("\n")


def make_skill(name: str, description: str, instructions: str = "", script: str | None = None,
               network=None, timeout=None) -> Skill:
    name = check_name(name)
    description = " ".join(str(description or "").split())
    if not description:
        raise SkillError("a skill needs a description: when to use it")
    if len(description) > MAX_DESCRIPTION:
        raise SkillError(f"the description can be at most {MAX_DESCRIPTION} characters")
    instructions = str(instructions or "").strip()
    if len(instructions) > MAX_INSTRUCTIONS:
        raise SkillError(f"instructions can be at most {MAX_INSTRUCTIONS} characters")
    if script is not None:
        script = str(script)
        if not script.strip():
            script = None
        elif len(script) > MAX_SCRIPT:
            raise SkillError(f"a script can be at most {MAX_SCRIPT // 1000} KB")
    try:
        timeout = DEFAULT_TIMEOUT if timeout in (None, "") else int(timeout)
    except (TypeError, ValueError):
        raise SkillError("timeout is a number of seconds") from None
    if not 1 <= timeout <= MAX_TIMEOUT:
        raise SkillError(f"timeout is 1 to {MAX_TIMEOUT} seconds")
    return Skill(name, description, instructions, check_hosts(network), timeout, script)


def _names_in(root: Path | None) -> list[str]:
    if root is None or not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir()
                  if p.is_dir() and NAME.fullmatch(p.name) and (p / SKILL_FILE).is_file())


class Skills:
    def __init__(self, root: str | Path, builtin: str | Path | None = BUILTIN) -> None:
        self.root = Path(root)
        self.builtin = Path(builtin) if builtin is not None else None

    # ------------------------------------------------------------ reading

    def is_builtin(self, name: str) -> bool:
        return name in _names_in(self.builtin)

    def own_names(self) -> list[str]:
        """The owner's skills (not the built-in ones)."""
        return [n for n in _names_in(self.root) if not self.is_builtin(n)]

    def names(self) -> list[str]:
        return sorted(set(_names_in(self.builtin)) | set(self.own_names()))

    def load(self, name: str) -> Skill:
        builtin = self.is_builtin(check_name(name))
        folder = (self.builtin if builtin else self.root) / name
        if not (folder / SKILL_FILE).is_file():
            raise SkillError(f"there is no skill {name!r}")
        meta, body = _front_matter((folder / SKILL_FILE).read_text(encoding="utf-8"))
        if meta.get("name", name) != name:
            raise SkillError(f"skills/{name}/SKILL.md says its name is {meta.get('name')!r}")
        script = folder / SCRIPT_FILE
        skill = make_skill(name, meta.get("description", ""), body,
                           script.read_text(encoding="utf-8") if script.is_file() else None,
                           meta.get("network"), meta.get("timeout"))
        return replace(skill, builtin=True) if builtin else skill

    def all(self) -> tuple[list[Skill], list[str]]:
        """The skills that load, and an error line for each one that doesn't."""
        good, bad = [], []
        for n in self.names()[:MAX_SKILLS]:
            try:
                good.append(self.load(n))
            except (SkillError, OSError, yaml.YAMLError) as e:
                bad.append(f"{n}: {e}")
        return good, bad

    def _approved(self) -> dict:
        try:
            data = json.loads((self.root / APPROVED).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def approved(self, skill: Skill) -> bool:
        if skill.script is None:
            return False
        if skill.builtin:
            return True  # part of the installed code
        return self._approved().get(skill.name) == skill.digest()

    # ------------------------------------------------------------ writing

    def approve(self, skill: Skill) -> None:
        """The owner read this exact script and these permissions and said yes."""
        if skill.script is None:
            raise SkillError(f"{skill.name} has no script to approve")
        if skill.builtin:
            return
        with _lock:
            data = self._approved()
            data[skill.name] = skill.digest()
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / APPROVED).write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")

    def save(self, skill: Skill) -> None:
        """Write (or replace) a skill. Its approval goes away unless the script
        and permissions are exactly what was approved."""
        if self.is_builtin(skill.name):
            raise SkillError(f"{skill.name} is a built-in skill: choose another name")
        with _lock:
            if skill.name not in self.own_names() and len(self.own_names()) >= MAX_SKILLS:
                raise SkillError(f"there are already {MAX_SKILLS} skills")
            folder = self.root / skill.name
            folder.mkdir(parents=True, exist_ok=True)
            meta = {"name": skill.name, "description": skill.description}
            if skill.network:
                meta["network"] = list(skill.network)
            if skill.timeout != DEFAULT_TIMEOUT:
                meta["timeout"] = skill.timeout
            text = "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n" + skill.instructions
            (folder / SKILL_FILE).write_text(text.rstrip("\n") + "\n", encoding="utf-8")
            script = folder / SCRIPT_FILE
            if skill.script is not None:
                script.write_text(skill.script, encoding="utf-8")
            elif script.exists():
                script.unlink()

    def remove(self, name: str) -> bool:
        if self.is_builtin(check_name(name)):
            raise SkillError(f"{name} is built in (turn built-in skills off with skills: {{builtin: false}})")
        folder = self.root / name
        if not folder.is_dir():
            return False
        with _lock:
            shutil.rmtree(folder)
            data = self._approved()
            if data.pop(name, None) is not None:
                (self.root / APPROVED).write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        return True

    # ------------------------------------------------------------ for the planner

    def context(self) -> str:
        """The skills as the planner sees them: the owner's own instructions."""
        good, _ = self.all()
        if not good:
            return ""
        blocks, used = [], 0
        for s in sorted(good, key=lambda s: s.builtin):  # the owner's own first: never cut for a built-in one
            if s.builtin:
                how = "built in" + (f", reaches {s.reach()}" if s.network else "")
            elif s.script is None:
                how = "no script: instructions only"
            elif self.approved(s):
                how = "script: approved" + (f", reaches {s.reach()}" if s.network else ", no network")
            else:
                how = "script: NOT approved yet (it can't run; the owner can approve it)"
            block = f"[{s.name}] {s.description} ({how})"
            if s.instructions and used + len(s.instructions) <= MAX_CONTEXT:
                block += f"\n{s.instructions}"
                used += len(s.instructions)
            elif s.instructions:
                block += "\n(instructions too long to show here; the owner can shorten them)"
            blocks.append(block)
        return "The owner's skills:\n" + "\n\n".join(blocks)
