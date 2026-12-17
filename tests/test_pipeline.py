"""The whole path on this machine, with a throwaway software key and local repos:
release-cut.sh -> build.yml -> release-sign.sh -> publish.yml (R2 and GitHub through stand-ins
in tests/fakes), including re-runs after a partial publish. No network, no hardware key.

The workflows' jobs run from the YAML files themselves (tests/wfrun.py: every run: block, env:
value and if: as written); only the uses: steps (checkout, artifacts) and the stub MSI step
(sudo, apt) are stood in for here. So a change in a workflow can make these tests fail
(review 2, L2). The names are the rehearsal's (REHEARSAL.md), so the messages these tests see
are the ones REHEARSAL.md quotes (test_rehearsal_quotes).

Run: python3 -m unittest discover -s tests   (needs git, ssh-keygen, jq, bash)
"""

import calendar
import fcntl
import filecmp
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest

import wfrun

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
TOOLS = os.path.join(REPO, "tools")
NS = "pyrovision-release-staging"
PRINCIPAL = "release@pyrovision.app"
SNAPSHOT_OF = "0123456789abcdef0123456789abcdef01234567"
REL_REPO = "STAGING/rh-releases"
SRC_REPO = "STAGING/rh-source"
PKG = "https://pkg.rehearsal.invalid"
TAG_NAME = "Pyrovision"
TAG_EMAIL = "release@pyrovision.app"
MSI_STEP = "a minimal real MSI (installs one text file), so the Azure signing test has one"
APK_STEP = "a minimal real APK (no code), so the APK signing test has one"
AZURE = {k: "x" for k in ("AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_SIGNING_ENDPOINT",
                          "AZURE_SIGNING_ACCOUNT", "AZURE_SIGNING_PROFILE")}


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.captured = []
        self.env = dict(os.environ)
        self.remote = self.p("source.git")
        # the releases repo's main as GitHub has it now (tools/main-signers.sh fetches it)
        self.rel_main = self.p("releases-main.git")
        self.env.update({
            # the fakes first, then this test's own Python: the tools run on the version under test
            "PATH": os.pathsep.join([os.path.join(HERE, "fakes"), os.path.dirname(sys.executable),
                                     os.environ["PATH"]]),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            # build.yml fetches https://github.com/$SOURCE_REPO: here that is the local bare repo
            "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": f"url.{self.remote}.insteadOf",
            "GIT_CONFIG_VALUE_0": f"https://github.com/{SRC_REPO}",
            "GIT_CONFIG_KEY_1": f"url.{self.rel_main}.insteadOf",
            "GIT_CONFIG_VALUE_1": f"https://github.com/{REL_REPO}",
            "FAKE_R2": self.p("r2"), "FAKE_GH": self.p("gh"), "FAKE_PKG_BASE": PKG,
            "R2_ENDPOINT": "https://r2.invalid", "R2_BUCKET": "bucket",
            "GITHUB_REPOSITORY": REL_REPO, "TMPDIR": self.d, "PV_IMMUTABLE_WAIT": "0",
            "PV_LIST_TRIES": "3", "PV_LIST_SLEEP": "0",
        })
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMITTER_DATE", "GIT_AUTHOR_DATE"):
            self.env.pop(k, None)
        os.makedirs(self.p("r2"))
        os.makedirs(self.p("gh", "runs"))
        self.vars = {"PV_STUB_PAYLOAD": "1", "RELEASE_NAMESPACE": NS, "SOURCE_REPO": SRC_REPO,
                     "PKG_BASE": PKG, "R2_BUCKET": "bucket", "R2_ENDPOINT": "https://r2.invalid"}
        self.runs = 0
        self.last_build_second = 0
        self.key = self.p("key")
        self.run_ok("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", self.key)
        with open(self.key + ".pub") as f:
            pub = " ".join(f.read().split()[:2])
        self.signers = self.p("allowed_signers")
        with open(self.signers, "w") as f:
            f.write(f'{PRINCIPAL} namespaces="git,{NS}" {pub} test\n')
        # the local snapshot repo (remote "github" as public-export.py init sets it) and the
        # "GitHub" source repo
        self.pub = self.p("public")
        self.run_ok("git", "init", "-q", "-b", "main", self.pub)
        # the snapshot repo's own identity: never the tag's (review 4, L2)
        self.git(self.pub, "config", "user.name", "Agent")
        self.git(self.pub, "config", "user.email", "agent@snapshot.invalid")
        self.git(self.pub, "remote", "add", "github", self.remote)
        self.run_ok("git", "init", "-q", "--bare", "-b", "main", self.remote)
        # the releases repo's updates branch
        self.updates = self.p("releases.git")
        self.run_ok("git", "init", "-q", "--bare", "-b", "main", self.updates)
        seed = self.p("seed")
        self.run_ok("git", "init", "-q", "-b", "updates", seed)
        with open(os.path.join(seed, "README"), "w") as f:
            f.write("update files only\n")
        self.git(seed, "add", "README")
        self.git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "start")
        self.git(seed, "push", "-q", self.updates, "updates")
        self.run_ok("git", "init", "-q", "--bare", "-b", "main", self.rel_main)
        self.rel_work = self.p("releases-main-work")
        self.run_ok("git", "init", "-q", "-b", "main", self.rel_work)
        self.main_sha()

    def tearDown(self):
        self.tmp.cleanup()

    # ------------------------------------------------------------------------ helpers

    def p(self, *parts):
        return os.path.join(self.d, *parts)

    def sh(self, *cmd, env=None, input=None):
        r = subprocess.run(cmd, env=env or self.env, capture_output=True, text=True, input=input)
        self.captured.append(r.stdout + r.stderr)
        return r

    def run_ok(self, *cmd, env=None):
        r = self.sh(*cmd, env=env)
        self.assertEqual(r.returncode, 0, f"{cmd}:\n{r.stdout}\n{r.stderr}")
        return r.stdout

    def git(self, repo, *args):
        return self.run_ok("git", "-C", repo, *args)

    def snapshot(self, version, engine_release=None, subject=None):
        with open(os.path.join(self.pub, "VERSION"), "w") as f:
            f.write(version + "\n")
        if engine_release is not None:
            os.makedirs(os.path.join(self.pub, "engine"), exist_ok=True)
            with open(os.path.join(self.pub, "engine", "UPSTREAM"), "w") as f:
                f.write(f"release={engine_release}\n")
        with open(os.path.join(self.pub, "app.txt"), "a") as f:
            f.write(f"app {version}\n")
        self.git(self.pub, "add", "-A")
        self.git(self.pub, "commit", "-q", "-m",
                 subject or f"Pyrovision {version}, snapshot of {SNAPSHOT_OF}\n\nSource snapshot.")

    def cut(self, version, signers=None, extra=None, notes_text=None):
        notes = self.p(f"notes-{version}.txt")
        with open(notes, "w") as f:
            f.write(notes_text or f"Pyrovision {version}.\n\n# this line stays\n")
        env = dict(self.env, PV_PUBLIC_REPO=self.pub, PV_SOURCE_REMOTE=self.remote,
                   PV_SIGNING_KEY=self.key, PV_PUSH_KEY=self.p("no-push-key"),
                   PV_SIGNERS=signers or self.signers, PV_CHECK_HISTORY="skip",
                   PV_TAG_NAME=TAG_NAME, PV_TAG_EMAIL=TAG_EMAIL)
        env.update(extra or {})
        return self.sh("bash", os.path.join(REPO, "local", "release-cut.sh"), version, notes, env=env)

    def local_tag(self, tag):
        return self.sh("git", "-C", self.pub, "rev-parse", "-q", "--verify", f"refs/tags/{tag}").returncode == 0

    def remote_tag(self, tag):
        return self.sh("git", "-C", self.remote, "rev-parse", "-q", "--verify", f"refs/tags/{tag}").returncode == 0

    def main_commit(self, signers_text):
        """A commit on the releases repo's main with this allowed_signers; returns its id."""
        with open(os.path.join(self.rel_work, "allowed_signers"), "w") as f:
            f.write(signers_text)
        self.git(self.rel_work, "add", "allowed_signers")
        self.git(self.rel_work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                 "--allow-empty", "-m", "allowed_signers")
        self.git(self.rel_work, "push", "-q", self.rel_main, "main")
        return self.git(self.rel_work, "rev-parse", "HEAD").strip()

    def main_sha(self):
        """main's head, after a commit of self.signers if main does not hold it yet: a test that
        edits self.signers edits main, as a merged pull request would."""
        with open(self.signers) as f:
            want = f.read()
        r = self.sh("git", "-C", self.rel_work, "show", "HEAD:allowed_signers")
        if r.returncode != 0 or r.stdout != want:
            return self.main_commit(want)
        return self.git(self.rel_work, "rev-parse", "HEAD").strip()

    # --- GitHub, stood in for: the uses: steps and the run records

    def uses(self, run_id, sha=None):
        def checkout(ws, w):
            if w.get("ref") == "updates":
                dst = os.path.join(ws, w["path"])
                shutil.rmtree(dst, ignore_errors=True)
                r = self.sh("git", "clone", "-q", "-b", "updates", self.updates, dst)
                return r.returncode == 0, r.stderr
            # the releases repo at the run's commit (GITHUB_SHA): this draft's tools and the
            # allowed_signers of that commit
            shutil.copytree(TOOLS, os.path.join(ws, "tools"), dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("__pycache__"))
            r = self.sh("git", "-C", self.rel_main, "show", f"{sha or 'main'}:allowed_signers")
            if r.returncode != 0:
                return False, r.stderr
            with open(os.path.join(ws, "allowed_signers"), "w") as f:
                f.write(r.stdout)
            return True, "checked out main"

        def upload(ws, w):
            src = os.path.join(ws, w["path"].rstrip("/"))
            dst = self.p("artifacts", str(run_id), w["name"])
            if os.path.isdir(src):
                if w.get("if-no-files-found") == "error" and not os.listdir(src):
                    return False, f"no files in {w['path']}"
                shutil.copytree(src, dst)
            elif os.path.isfile(src):
                os.makedirs(dst)
                shutil.copy(src, dst)
            else:
                return False, f"No files were found with the provided path: {w['path']}"
            return True, f"uploaded artifact {w['name']}"

        def download(ws, w):
            src = self.p("artifacts", w.get("run-id") or str(run_id), w["name"])
            if not os.path.isdir(src):
                return False, f"Artifact not found for name: {w['name']}"
            shutil.copytree(src, os.path.join(ws, w["path"]), dirs_exist_ok=True)
            return True, f"downloaded artifact {w['name']}"

        def no(ws, w):
            return False, "azure/login does not run on this machine"

        return {"actions/checkout": checkout, "actions/upload-artifact": upload,
                "actions/download-artifact": download, "azure/login": no}

    def ctx(self, inputs, needs=None, ref="refs/heads/main", vars_=None, sha=None, secrets=None,
            attempt="1"):
        v = dict(self.vars)
        v.update(vars_ or {})
        return {"inputs": inputs, "vars": v, "needs": needs or {},
                "secrets": {"R2_ACCESS_KEY_ID": "fake", "R2_SECRET_ACCESS_KEY": "fake", **(secrets or {})},
                "github": {"ref": ref, "repository": REL_REPO, "token": "fake-token",
                           "sha": sha or self.main_sha(), "run_attempt": attempt}}

    def job(self, wf, job_id, run_id, ctx, env=None, replace=None):
        return wfrun.run_job(wf, job_id, ctx, self.p(f"ws-{run_id}-{job_id}"), env or self.env,
                             uses=self.uses(run_id, ctx["github"]["sha"]), replace=replace,
                             captured=self.captured)

    def build(self, tag, ref="refs/heads/main", vars_=None, env=None, upto=None, seq_after=None,
              sha=None, secrets=None, real_apk=False):
        """build.yml with TAG: every job from the file, in the order of its needs. Returns
        (run id, {job: Job}). The run is recorded for publish.yml's check (the fake gh)."""
        self.runs += 1
        run_id = str(self.runs)
        # the build writes its date from the clock: publish wants a later one than the last
        while int(time.time()) <= self.last_build_second:
            time.sleep(0.05)
        replace = self.stub_steps(real_apk)
        jobs, needs = {}, {}
        for job_id in wfrun.order("build.yml"):  # from the needs: in the file (review 3, L4)
            c = self.ctx({"tag": tag, **({"seq_after": seq_after} if seq_after is not None else {})},
                         needs=needs, ref=ref, vars_=vars_, sha=sha, secrets=secrets)
            j = self.job("build.yml", job_id, run_id, c, env=env, replace=replace)
            jobs[job_id] = j
            needs[job_id] = {"result": j.result, "outputs": j.outputs}
            if job_id == upto:
                break
        self.last_build_second = int(time.time())
        ok = all(j.result in ("success", "skipped") for j in jobs.values())
        with open(self.p("gh", "runs", f"{run_id}.json"), "w") as f:
            json.dump({"path": ".github/workflows/build.yml", "head_branch": ref.rsplit("/", 1)[-1],
                       "event": "workflow_dispatch", "status": "completed",
                       "conclusion": "success" if ok else "failure", "head_sha": "0" * 40,
                       "head_repository": {"full_name": REL_REPO},
                       "run_started_at": "2026-12-11T00:00:00Z"}, f)
        return run_id, jobs

    def stub_steps(self, real_apk=False):
        """The stand-ins for build.yml's MSI and APK steps (wixl and the SDK are not here)."""
        def stub_msi(ws, step_env):
            name = os.path.join(ws, "out", "win", f"Pyrovision-Host-{step_env['VERSION']}-x64.msi")
            with open(name, "w") as f:
                f.write(f"PYROVISION STUB PAYLOAD {step_env['VERSION']} (not an MSI)\n")
            return True, "stand-in MSI (wixl needs apt and sudo)"

        def stub_apk(ws, step_env):
            os.makedirs(os.path.join(ws, "out", "apk"), exist_ok=True)
            with open(os.path.join(ws, "out", "apk", f"pyrovision-tv-{step_env['VERSION']}.apk"), "w") as f:
                f.write(f"PYROVISION STUB PAYLOAD {step_env['VERSION']} (not an APK)\n")
            return True, "stand-in APK (an Android SDK is not needed here)", {"apk": "1"}

        replace = {MSI_STEP: stub_msi}
        if not real_apk:
            replace[APK_STEP] = stub_apk
        return replace

    def rerun(self, run_id, jobs, tag, attempt, start=None, vars_=None, env=None, secrets=None):
        """Attempt ATTEMPT of build.yml run RUN_ID as GitHub makes it (docs page "Re-running
        workflows and jobs"): the jobs in START (None: "Re-run all jobs") and every job that
        depends on them run again; the others keep their result and outputs from JOBS, the
        earlier attempt. Returns {job: Job} of the whole run after this attempt."""
        wf = wfrun.workflow("build.yml")
        order = wfrun.order("build.yml")
        again = set(order) if start is None else set(start)
        for job_id in order:
            if any(n in again for n in wfrun.declared_needs(wf, job_id)):
                again.add(job_id)
        out, needs = dict(jobs), {}
        for job_id in order:
            if job_id in again:
                c = self.ctx({"tag": tag}, needs=needs, vars_=vars_, secrets=secrets, attempt=attempt)
                out[job_id] = wfrun.run_job("build.yml", job_id, c, self.p(f"ws-{run_id}-a{attempt}-{job_id}"),
                                            env or self.env, uses=self.uses(run_id, c["github"]["sha"]),
                                            replace=self.stub_steps(), captured=self.captured)
            needs[job_id] = {"result": out[job_id].result, "outputs": out[job_id].outputs}
        return out

    def built(self, tag, **kw):
        run_id, jobs = self.build(tag, **kw)
        for j in jobs.values():
            self.assertIn(j.result, ("success", "skipped"), j)
        self.assertEqual(jobs["manifest"].result, "success", jobs)
        return run_id

    def release_of(self, run_id):
        return self.p("artifacts", run_id, "release", "release.json")

    def files_of(self, run_id):
        return self.p("artifacts", run_id, "files")

    def sign_env(self, ns=NS):
        return dict(self.env, PV_SIGNING_KEY=self.key, PV_SIGNERS=self.signers, PV_NAMESPACE=ns,
                    PV_RELEASES_REPO=REL_REPO, PV_PKG_BASE=PKG, PV_SIGN_LOG=self.p("signed.log"))

    SIGN = os.path.join(REPO, "local", "release-sign.sh")

    def sign_sh(self, rel, env=None, answer="y\n", by_path=False, interrupt_at=None):
        """release-sign.sh as the owner runs it: in a terminal. The script reads its question's
        answer (and ssh-keygen the PIN) from /dev/tty, so it gets a real one: a pseudo-terminal
        made the controlling terminal of a new session, with ANSWER typed ahead. The script has
        no switch to skip the terminal (review 5, L7): nothing in the environment can stand in
        for one. Returns a CompletedProcess with .tty = what the terminal showed."""
        master, slave = os.openpty()

        def controlling_terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        cmd = ([self.SIGN] if by_path else ["bash", self.SIGN]) + [rel]
        try:
            proc = subprocess.Popen(cmd, env=env or self.sign_env(), stdin=slave, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, preexec_fn=controlling_terminal)
        finally:
            os.close(slave)
        os.write(master, answer.encode())
        shown = []

        def drain():
            while True:
                try:
                    b = os.read(master, 4096)
                except OSError:
                    return
                if not b:
                    return
                shown.append(b)

        t = threading.Thread(target=drain, daemon=True)
        t.start()
        if interrupt_at:  # Ctrl-C once the terminal shows INTERRUPT_AT (to the whole session)
            deadline = time.time() + 60
            while interrupt_at.encode() not in b"".join(shown) and time.time() < deadline:
                time.sleep(0.05)
            os.killpg(proc.pid, signal.SIGINT)
        try:
            out, err = proc.communicate(timeout=120)
        finally:
            t.join(5)
            os.close(master)
        r = subprocess.CompletedProcess(cmd, proc.returncode, out, err)
        r.tty = b"".join(shown).decode("utf-8", "replace").replace("\r\n", "\n")
        self.captured.append(r.stdout + r.stderr + r.tty)
        self.assertNotIn("no terminal", r.stderr, "the pseudo-terminal did not reach the script")
        return r

    def sign_without_terminal(self, cmd):
        """CMD in a new session (no controlling terminal), with answers and a PIN on stdin."""
        with open(self.p("answers"), "w") as f:
            f.write("y\n123456\n")
        with open(self.p("answers")) as stdin:
            r = subprocess.run(cmd, env=self.sign_env(), stdin=stdin, capture_output=True, text=True,
                               start_new_session=True, timeout=120)
        self.captured.append(r.stdout + r.stderr)
        return r

    def sign(self, run_id, env=None):
        """What the owner does: download `release` (R3), release-sign.sh (R4). Returns
        (output, sig_b64, path of the signed copy)."""
        r, rel = self.try_sign(run_id, env)
        self.assertEqual(r.returncode, 0, f"release-sign.sh:\n{r.stdout}\n{r.stderr}")
        b64 = r.stdout.rstrip("\n").split("\n")[-1]
        self.assertRegex(b64, r"^[A-Za-z0-9+/]+={0,2}$")
        return r.stdout, b64, rel

    def try_sign(self, run_id, env=None):
        d = self.p(f"signed-{run_id}")
        os.makedirs(d, exist_ok=True)
        rel = os.path.join(d, "release.json")
        shutil.copyfile(self.release_of(run_id), rel)
        return self.sign_sh(rel, env=env), rel

    SEQ_REFUSED = re.compile(r"that seq is used up\. Build again with seq_after (\d+) \(build\.yml\)")

    def build_and_sign(self, tag, **kw):
        """What the owner does under the seq rule (README.md): build, sign; when release-sign.sh
        refuses a used seq, build again with the seq_after it names, and sign that. Returns
        (run id, sig_b64, the refusal or None)."""
        run_id = self.built(tag, **kw)
        r, _ = self.try_sign(run_id)
        if r.returncode == 0:
            return run_id, r.stdout.rstrip("\n").split("\n")[-1], None
        m = self.SEQ_REFUSED.search(r.stderr)
        self.assertTrue(m, r.stdout + r.stderr)
        run_id = self.built(tag, seq_after=m.group(1), **kw)
        return run_id, self.sign(run_id)[1], m.group(0)

    def test_sign_refuses_the_tag_namespace(self):
        """release-sign.sh signs only in the two release namespaces: never in `git`, so the one
        key cannot make a tag signature through it (README "What your PC trusts")."""
        self.snapshot("0.0.1", engine_release=12)
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        rel = self.release_of(self.built("v0.0.1"))
        for ns in ("git", "file", ""):
            r = self.sign_sh(rel, env=self.sign_env(ns))
            self.assertNotEqual(r.returncode, 0, ns)
            self.assertIn("PV_NAMESPACE is not set" if ns == "" else
                          f"PV_NAMESPACE {ns} is not pyrovision-release or pyrovision-release-staging", r.stderr)
            self.assertFalse(os.path.exists(rel + ".sig"), ns)

    def publish(self, run_id, sig_b64, ref="refs/heads/main", vars_=None, env=None, only=None, sha=None):
        """publish.yml: job check, then job publish (the approval is GitHub's; here it is given).
        only="publish" runs the publish job alone (its own checks, without check's verdict)."""
        self.runs += 1
        pid = str(self.runs)
        inputs = {"run_id": run_id, "sig_b64": sig_b64}
        jobs = {}
        if only != "publish":
            jobs["check"] = self.job("publish.yml", "check", pid, self.ctx(inputs, ref=ref, vars_=vars_, sha=sha), env=env)
            if jobs["check"].result != "success":
                return jobs
        needs = {"check": {"result": "success", "outputs": {"run": run_id}}}
        jobs["publish"] = self.job("publish.yml", "publish", pid,
                                   self.ctx(inputs, needs=needs, ref=ref, vars_=vars_, sha=sha), env=env)
        return jobs

    def published(self, jobs):
        self.assertEqual(jobs.get("check", jobs["publish"]).result, "success", jobs)
        self.assertEqual(jobs["publish"].result, "success", jobs)

    def check_next(self, rel, files, now=None):
        """publish's check-files call, at a chosen time (the 72-hour rule)."""
        co = self.p("check-co")
        shutil.rmtree(co, ignore_errors=True)
        self.run_ok("git", "clone", "-q", "-b", "updates", self.updates, co)
        ch = self.run_ok("jq", "-r", ".channel", rel).strip()
        return self.sh("python3", os.path.join(TOOLS, "check-files.py"), rel, "--files", files,
                       "--published", os.path.join(co, "v2", f"{ch}.json"), "--namespace", NS,
                       "--repo", REL_REPO, "--pkg-base", PKG,
                       "--next", *(["--now", str(now)] if now is not None else []))

    def daily(self, use_default="true"):
        """daily.yml's checks that run here: updates and R2, and the OIDC template. The step
        that downloads the release pages needs GitHub (rehearsal tests 13 and 18)."""
        with open(self.p("gh", "oidc_use_default"), "w") as f:
            f.write(use_default)
        self.runs += 1
        skip = {"the newest release page of each channel holds the signed files":
                lambda ws, e: (True, "not run on this machine")}
        return self.job("daily.yml", "check", str(self.runs), self.ctx({}), replace=skip)

    def state(self):
        """Everything published: R2 objects, GitHub releases, the updates branch head."""
        objs = {}
        for root, _, names in os.walk(self.p("r2", "bucket")):
            for n in names:
                with open(os.path.join(root, n), "rb") as f:
                    objs[os.path.relpath(os.path.join(root, n), self.p("r2"))] = f.read()
        rels = open(self.p("gh", "releases.json")).read() if os.path.exists(self.p("gh", "releases.json")) else ""
        head = self.git(self.updates, "rev-parse", "refs/heads/updates")
        return objs, rels, head

    # ------------------------------------------------------------------------ the path

    def test_tools_run_on_this_python(self):
        out = self.run_ok("python3", "-c", "import sys; print(sys.version_info[:2])")
        self.assertEqual(out.strip(), str(sys.version_info[:2]))

    def test_tag_build_sign_publish_and_reruns(self):
        self.snapshot("0.0.1")
        r = self.cut("0.0.1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK v0.0.1 -> ", r.stdout)
        tagger = self.git(self.remote, "cat-file", "tag", "v0.0.1")
        tag_id = self.git(self.remote, "rev-parse", "v0.0.1")
        self.assertFalse(self.local_tag("v0.0.1"), "the snapshot repo was written to")
        self.assertIn(f"tagger {TAG_NAME} <{TAG_EMAIL}> ", tagger)
        self.assertIn(" +0000\n", tagger)
        self.assertIn("# this line stays", tagger)
        # a re-run signs again (the tag of a run is never kept, review 3 M2); the remote already
        # holds v0.0.1, so the atomic push is refused and main does not move either
        time.sleep(1.1)  # another second: another tag object
        r = self.cut("0.0.1")
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("already exists", r.stdout)
        self.assertIn("release-cut: the push failed; with --atomic the remote took all of it or none of it", r.stderr)
        self.assertEqual(self.git(self.remote, "rev-parse", "v0.0.1"), tag_id)

        run = self.built("v0.0.1")
        self.assertEqual(self.build("v0.0.1")[1]["sign-windows"].result, "skipped")  # Azure unset
        out, b64, _ = self.sign(run)
        self.assertIn("release.json sha256 starts:", out)

        # a partial publish: R2 fails after two objects
        jobs = self.publish(run, b64, env=dict(self.env, FAKE_R2_FAIL_AFTER="2"))
        self.assertEqual(jobs["publish"].result, "failure")
        os.unlink(self.p("r2", "count"))
        # GitHub fails after one upload: a draft with one asset stays
        jobs = self.publish(run, b64, env=dict(self.env, FAKE_GH_FAIL_UPLOAD_AFTER="1"))
        self.assertEqual(jobs["publish"].result, "failure")
        self.assertIn('"draft": true', open(self.p("gh", "releases.json")).read())
        os.unlink(self.p("gh", "count"))
        # the re-run finishes it
        jobs = self.publish(run, b64)
        self.published(jobs)
        objs, rels, head = self.state()
        self.assertIn("bucket/updates/v2/public.json", objs)
        self.assertIn("bucket/updates/v2/archive/public/1-1.json.sig", objs)
        self.assertIn('"draft": false', rels)
        self.assertIn("public 0.0.1", self.git(self.updates, "log", "-1", "--format=%s", "updates"))
        # and one more re-run changes nothing that is already there
        puts = open(self.p("r2", "puts.log")).read()
        calls = open(self.p("gh", "calls.log")).read()
        jobs = self.publish(run, b64)
        self.published(jobs)
        self.assertIn("already published: v0.0.1, assets match", jobs["publish"].log)
        self.assertEqual(self.state(), (objs, rels, head))
        self.assertEqual(open(self.p("r2", "puts.log")).read(), puts)
        self.assertEqual(open(self.p("gh", "calls.log")).read(), calls)
        self.assertEqual(self.daily().result, "success", "daily after a publish")

        # the next release takes seq 2; the old one can't be published over it afterwards
        self.snapshot("0.0.2")
        self.assertEqual(self.cut("0.0.2").returncode, 0)
        run2 = self.built("v0.0.2")
        self.assertEqual(self.run_ok("jq", ".seq", self.release_of(run2)).strip(), "2")
        _, b64_2, _ = self.sign(run2)
        self.published(self.publish(run2, b64_2))
        jobs = self.publish(run, b64)
        self.assertEqual(jobs["check"].result, "failure")
        self.assertIn("ours (1, 1) is below the published (1, 2) (root_version, seq)", jobs["check"].log)
        co = self.p("old-co")
        self.run_ok("git", "clone", "-q", "-b", "updates", self.updates, co)
        rel = self.release_of(run)
        shutil.copyfile(rel, self.p("old.json"))
        with open(self.p("old.json.sig"), "w") as f:
            f.write("unused\n")
        r = self.sh("bash", os.path.join(TOOLS, "commit-updates.sh"), co, self.p("old.json"), self.p("old.json.sig"))
        self.assertNotEqual(r.returncode, 0)
        r = self.sh("bash", os.path.join(TOOLS, "r2-upload.sh"), "manifest", self.p("old.json"),
                    self.p("old.json.sig"), self.files_of(run))
        self.assertNotEqual(r.returncode, 0)

    def test_release_list_behind_a_change(self):
        """GitHub's release list can miss a change just made (rehearsal test 4)."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run = self.built("v0.0.1")
        _, b64, _ = self.sign(run)
        # never caught up: stops on the draft, nothing is published
        jobs = self.publish(run, b64, env=dict(self.env, FAKE_GH_LIST_LAG="99"))
        self.assertEqual(jobs["publish"].result, "failure")
        self.assertIn("the draft v0.0.1 is not listed after creating it", jobs["publish"].log)
        self.assertIn('"draft": true', self.state()[1])
        os.unlink(self.p("gh", "lag.json"))
        os.unlink(self.p("gh", "releases.json"))
        # two reads behind after each change: one publish goes through, with one draft made
        self.published(self.publish(run, b64, env=dict(self.env, FAKE_GH_LIST_LAG="2")))
        calls = open(self.p("gh", "calls.log")).read()
        self.assertEqual(calls.count("create v0.0.1"), 2)  # one per publish above
        self.assertEqual(calls.count("edit v0.0.1"), 1)

    def test_r2_switched_off_uploads_nothing(self):
        """publish.yml with R2_BUCKET unset: the R2 steps are skipped with a warning."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run = self.built("v0.0.1")
        _, b64, _ = self.sign(run)
        jobs = self.publish(run, b64, vars_={"R2_BUCKET": ""})
        self.published(jobs)
        self.assertIn("R2: nothing uploaded (R2_BUCKET unset)", jobs["publish"].summary)
        self.assertFalse(os.path.exists(self.p("r2", "puts.log")))

    def test_r2_paths_and_daily_r2_check(self):
        """The R2 upload of publish.yml with the stand-in (REHEARSAL.md test 21): the design's
        keys and cache headers, and daily.yml noticing an R2 copy that is missing."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run = self.built("v0.0.1")
        _, b64, _ = self.sign(run)
        self.published(self.publish(run, b64))
        puts = [l.split("\t") for l in open(self.p("r2", "puts.log")).read().splitlines()]
        keys = [k for k, _, _ in puts]
        self.assertEqual(keys[-6:], ["releases/0.0.1/release.json", "releases/0.0.1/release.json.sig",
                                     "updates/v2/public.json.sig", "updates/v2/public.json",
                                     "updates/v2/archive/public/1-1.json",
                                     "updates/v2/archive/public/1-1.json.sig"])
        self.assertIn("source/pyrovision-source-0.0.1.tar.gz", keys)
        self.assertIn("releases/0.0.1/Pyrovision-Host-0.0.1-x64.msi", keys)
        cache = dict((k, c) for k, c, _ in puts)
        self.assertEqual(cache["updates/v2/public.json"], "no-cache")
        self.assertEqual(cache["releases/0.0.1/release.json"], "public, max-age=31536000, immutable")
        self.assertEqual(self.daily().result, "success")
        # REHEARSAL.md test 18 steps 7 and 8: an object deleted on the bucket, then the same
        # publish again puts it back
        os.unlink(self.p("r2", "bucket", "updates", "v2", "public.json.sig"))
        d = self.daily()
        self.assertEqual(d.result, "failure")
        self.assertIn("public.json.sig on R2 is missing or differs from branch updates", d.log)
        jobs = self.publish(run, b64)
        self.published(jobs)
        self.assertIn("uploaded updates/v2/public.json.sig", jobs["publish"].log)
        self.assertIn("already there: updates/v2/public.json\n", jobs["publish"].log)
        self.assertEqual(self.daily().result, "success")

    def test_tag_by_an_unlisted_key_is_not_signed(self):
        self.snapshot("0.0.1")
        other = self.p("other_signers")
        self.run_ok("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "x", "-f", self.p("k2"))
        with open(self.p("k2.pub")) as f:
            k2 = " ".join(f.read().split()[:2])
        with open(other, "w") as f:
            f.write(f'{PRINCIPAL} namespaces="git" {k2}\n')
        r = self.cut("0.0.1", signers=other)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not in", r.stdout + r.stderr)
        self.assertNotIn("PIN", r.stdout)
        self.assertFalse(self.local_tag("v0.0.1"), "a local tag was left")
        self.assertFalse(self.remote_tag("v0.0.1"), "the tag reached the remote")

    def test_wrong_namespace_signature_does_not_verify(self):
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        _, _, rel = self.sign(self.built("v0.0.1"))
        r = self.sh("ssh-keygen", "-Y", "verify", "-f", self.signers, "-I", PRINCIPAL,
                    "-n", "pyrovision-release", "-s", rel + ".sig", input=open(rel).read())
        self.assertNotEqual(r.returncode, 0)

    # ------------------------------------------------------------- the stub guard (H2)

    def test_stub_never_under_the_production_namespace(self):
        """H2: build.yml stops a stub under production; the checker and the signer refuse one."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        _, jobs = self.build("v0.0.1", vars_={"RELEASE_NAMESPACE": "pyrovision-release"})
        self.assertEqual(jobs["verify-tag"].result, "failure")
        self.assertIn("a STUB PAYLOAD build with the production namespace", jobs["verify-tag"].log)
        self.assertEqual(jobs["manifest"].result, "skipped")
        _, jobs = self.build("v0.0.1", vars_={"PV_STUB_PAYLOAD": ""})
        self.assertEqual(jobs["verify-tag"].result, "failure")
        self.assertIn("PV_STUB_PAYLOAD is off but the real build jobs are still TODO blocks", jobs["verify-tag"].log)
        run = self.built("v0.0.1")  # a stub under the staging namespace: allowed
        rel, files = self.release_of(run), self.files_of(run)
        self.assertIn("PYROVISION STUB PAYLOAD", self.run_ok("jq", "-r", ".notes", rel).split("\n")[0])
        r = self.sh("python3", os.path.join(TOOLS, "check-files.py"), rel, "--files", files,
                    "--namespace", "pyrovision-release")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("STUB PAYLOAD", r.stdout)
        r = self.sign_sh(rel,
                    env=self.sign_env("pyrovision-release"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("STUB PAYLOAD", r.stdout)
        self.assertNotIn("Sign it?", r.tty)
        self.assertNotIn("PIN", r.stdout)
        self.assertFalse(os.path.exists(rel + ".sig"))

    def test_stub_files_without_the_mark_are_refused_too(self):
        """H2, second check: stub files among the release files, notes without the mark (the
        writer called by hand without --stub, with the build's own inputs)."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run = self.built("v0.0.1")
        msgs = self.p("artifacts", run, "messages")
        tag_obj = open(os.path.join(msgs, "tag-object.txt")).read()
        commit = re.search(r"^object (\S+)", tag_obj, re.M).group(1)
        tree = re.search(r"^tree (\S+)", open(os.path.join(msgs, "commit-object.txt")).read(), re.M).group(1)
        co = self.p("co-nostub")
        self.run_ok("git", "clone", "-q", "-b", "updates", self.updates, co)
        rel = self.p("nostub.json")
        self.run_ok("python3", os.path.join(TOOLS, "make-release-json.py"), "build", "--tag", "v0.0.1",
                    "--repo", REL_REPO, "--commit", commit, "--tree", tree,
                    "--tag-object", os.path.join(msgs, "tag-object.txt"),
                    "--commit-object", os.path.join(msgs, "commit-object.txt"),
                    "--files", self.files_of(run), "--published", co, "--out", rel,
                    "--pkg-base", PKG, "--namespace", NS)
        self.assertNotIn("STUB", self.run_ok("jq", "-r", ".notes", rel))
        r = self.sh("python3", os.path.join(TOOLS, "check-files.py"), rel, "--files", self.files_of(run),
                    "--namespace", "pyrovision-release")
        self.assertNotEqual(r.returncode, 0)  # off the app's pins, or a stub file: either stops it

    # ------------------------------------------------------- release-sign.sh (M2, M6, L3)

    def test_sign_shows_every_address_before_the_key(self):
        """M6: the signer sees every download address before the PIN prompt, and one line
        with what is signed just above it (review 2, L3)."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run = self.built("v0.0.1")
        out, _, rel = self.sign(run)
        pin = out.index("PIN, then touch")
        for u in (f"{PKG}/releases/0.0.1/Pyrovision-Host-0.0.1-x64.msi",
                  f"https://github.com/{REL_REPO}/releases/download/v0.0.1/Pyrovision-Host-0.0.1-x64.msi",
                  f"{PKG}/source/pyrovision-source-0.0.1.tar.gz"):
            self.assertLess(out.index(u), pin, u)
        recap = out.rindex("SIGNING: public 0.0.1, seq 1, namespace pyrovision-release-staging, stub payload YES")
        self.assertLess(out.index("Notes (your signed tag's message)"), recap)
        self.assertEqual(out[recap:pin].count("\n"), 1, "the recap is the line just above the PIN line")
        # without the variables of the rehearsal's pins it refuses before the key
        env = self.sign_env()
        del env["PV_PKG_BASE"]
        os.unlink(rel + ".sig")
        r = self.sign_sh(rel, env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("Sign it?", r.tty)
        self.assertNotIn("PIN", r.stdout)

    def test_sign_logs_a_signature_that_fails_its_check(self):
        """review 2, L3: the log holds every signature made, even one that then fails verify."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run = self.built("v0.0.1")
        rel = self.p("s", "release.json")
        os.makedirs(self.p("s"))
        shutil.copyfile(self.release_of(run), rel)
        with open(self.p("empty_signers"), "w") as f:
            f.write(f"{PRINCIPAL} ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n")
        r = self.sign_sh(rel,
                    env=dict(self.sign_env(), PV_SIGNERS=self.p("empty_signers")))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(" pyrovision-release-staging public seq 1 0.0.1 ", open(self.p("signed.log")).read())
        # its closing line says a signature was made (review 5, L7): never "nothing was signed"
        self.assertIn("does NOT verify against", r.stderr)
        self.assertIn("A signature WAS made", r.stderr)
        self.assertTrue(os.path.exists(rel + ".sig"))

    def test_sign_refuses_without_a_terminal(self):
        """review 5, L7: without a controlling terminal ssh-keygen would read the PIN from its
        input (release.json). In a new session (no terminal) with answers on stdin, the script
        refuses before anything is written, by path and as `bash script`; the same file then
        signs in a terminal."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run = self.built("v0.0.1")
        rel = self.p("nt", "release.json")
        os.makedirs(self.p("nt"))
        shutil.copyfile(self.release_of(run), rel)
        for cmd in ([self.SIGN, rel], ["bash", self.SIGN, rel]):
            r = self.sign_without_terminal(cmd)
            self.assertNotEqual(r.returncode, 0, cmd)
            self.assertIn("release-sign: no terminal (/dev/tty cannot be opened)", r.stderr)
            self.assertIn("Nothing was written or signed", r.stderr)
            self.assertFalse(os.path.exists(self.p("signed.log")), cmd)
            self.assertFalse(os.path.exists(rel + ".sig") or os.path.exists(rel + ".sig.part"), cmd)
        self.assertEqual(self.sign_sh(rel).returncode, 0)

    def test_sign_asks_before_the_log_line(self):
        """review 5, M1: after the SIGNING line the script asks y/N on the terminal; anything but
        y (Enter, n, end of input) writes no log line and signs nothing, so the seq stays free:
        another file for it then signs."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run_a = self.built("v0.0.1")
        rel = self.p("ask", "release.json")
        os.makedirs(self.p("ask"))
        shutil.copyfile(self.release_of(run_a), rel)
        for answer in ("\n", "n\n", "N\n", "yy\n", "\x04"):
            with self.subTest(answer=answer):
                r = self.sign_sh(rel, answer=answer)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("SIGNING: public 0.0.1, seq 1", r.stdout)
                # the recap is on the terminal too, just above the question
                self.assertRegex(r.tty, r"SIGNING: public 0\.0\.1, seq 1, [^\n]*\nSign it\? A yes writes the line to the sign log")
                self.assertIn("[y/N]", r.tty)
                self.assertTrue(r.stderr.rstrip().endswith(
                    "release-sign: not signed (you did not answer y): nothing was written to the sign log or signed"), r.stderr)
                self.assertNotIn("PIN", r.stdout)
                self.assertFalse(os.path.exists(self.p("signed.log")))
                self.assertFalse(os.path.exists(rel + ".sig"))
        # the seq was not used: a second build of the tag (seq 1, other bytes) signs
        out, _, _ = self.sign(self.built("v0.0.1"))
        self.assertIn("SIGNING: public 0.0.1, seq 1", out)
        self.assertEqual(len(open(self.p("signed.log")).read().splitlines()), 1)

    def test_sign_advice_names_the_refused_seq(self):
        """review 5, M1, the reviewer's sequence: published seq 1; the log holds seq 2 (file A,
        abandoned) and seq 1001 (a build someone else started, stopped at the PIN). File B at
        seq 2 is refused with seq_after 2 (the refused seq), not 1001 (which the build refuses
        as too far above). With seq 3 used as well the advice is 3: the first seq_after at or
        above the refused seq whose next seq is free; that build gets seq 4 and publishes."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run1 = self.built("v0.0.1")
        self.published(self.publish(run1, self.sign(run1)[1]))
        with open(self.p("signed.log"), "a") as f:
            f.write("2026-12-11T10:00:00Z pyrovision-release-staging public seq 2 0.0.2 " + "a" * 64 + "\n")
            f.write("2026-12-11T10:05:00Z pyrovision-release-staging public seq 1001 0.0.2 " + "b" * 64 + "\n")
        self.snapshot("0.0.2")
        self.assertEqual(self.cut("0.0.2").returncode, 0)
        run_b = self.built("v0.0.2")
        r, rel_b = self.try_sign(run_b)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("release-sign: you already signed another release.json for pyrovision-release-staging "
                      "public seq 2: that seq is used up. Build again with seq_after 2 (build.yml), then sign that build",
                      r.stderr)
        self.assertNotIn("1001 (build.yml)", r.stderr)
        self.assertNotIn("Sign it?", r.tty)
        self.assertFalse(os.path.exists(rel_b + ".sig"))
        _, jobs = self.build("v0.0.2", seq_after="1001")  # the old advice: a dead end
        self.assertEqual(jobs["verify-tag"].result, "failure")  # before any signing job (review 6 M1)
        # seq 3 used too: the advice skips to the first seq_after whose next seq is free
        with open(self.p("signed.log"), "a") as f:
            f.write("2026-12-11T10:10:00Z pyrovision-release-staging public seq 3 0.0.2 " + "c" * 64 + "\n")
        r, _ = self.try_sign(run_b)
        self.assertIn("seq 2: that seq is used up. Build again with seq_after 3 (build.yml)", r.stderr)
        run_d = self.built("v0.0.2", seq_after="3")
        self.assertEqual(json.load(open(self.release_of(run_d)))["seq"], 4)
        self.published(self.publish(run_d, self.sign(run_d)[1]))

    def test_sign_closing_line_when_the_key_fails(self):
        """review 5, L2 and L7: a key ssh-keygen cannot use. The line is logged before the key
        (and stays), no .sig or .sig.part is left, and the closing line says so and what to do;
        the same file then signs, and another file for that seq is refused."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run = self.built("v0.0.1")
        rel = self.p("kf", "release.json")
        os.makedirs(self.p("kf"))
        shutil.copyfile(self.release_of(run), rel)
        bad = self.p("bad-key")
        with open(bad, "w") as f:
            f.write("not a key\n")
        os.chmod(bad, 0o600)
        r = self.sign_sh(rel, env=dict(self.sign_env(), PV_SIGNING_KEY=bad))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PIN, then touch the key when it blinks", r.stdout)
        self.assertIn("release-sign: the key did not sign (wrong PIN, no touch in time, key not plugged in): no ", r.stderr)
        self.assertIn("The sign log already holds the line for this file at seq 1; leave it.", r.stderr)
        self.assertIn(" pyrovision-release-staging public seq 1 0.0.1 ", open(self.p("signed.log")).read())
        self.assertFalse(os.path.exists(rel + ".sig") or os.path.exists(rel + ".sig.part"))
        self.assertEqual(self.sign_sh(rel).returncode, 0)  # the same file, the good key
        r, _ = self.try_sign(self.built("v0.0.1"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Build again with seq_after 1 (build.yml)", r.stderr)

    def test_sign_ctrl_c_at_the_pin(self):
        """review 5, L7: Ctrl-C while the key asks (here a key with a passphrase, which ssh-keygen
        asks for on the terminal) leaves no .sig or .sig.part, and the closing line says the log
        holds the line and the same file may be signed again."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run = self.built("v0.0.1")
        rel = self.p("cc", "release.json")
        os.makedirs(self.p("cc"))
        shutil.copyfile(self.release_of(run), rel)
        locked = self.p("locked-key")
        self.run_ok("ssh-keygen", "-q", "-t", "ed25519", "-N", "a passphrase", "-C", "x", "-f", locked)
        r = self.sign_sh(rel, env=dict(self.sign_env(), PV_SIGNING_KEY=locked), interrupt_at="passphrase")
        self.assertEqual(r.returncode, 130, r.stdout + r.stderr)
        self.assertIn("release-sign: stopped before a signature was written (no ", r.stderr)
        self.assertIn("The sign log holds the line for this file at seq 1: run this script again on the same release.json", r.stderr)
        self.assertFalse(os.path.exists(rel + ".sig") or os.path.exists(rel + ".sig.part"))
        self.assertIn(" pyrovision-release-staging public seq 1 0.0.1 ", open(self.p("signed.log")).read())
        self.assertEqual(self.sign_sh(rel).returncode, 0)

    def test_local_scripts_show_text_safely(self):
        """review 2, M-d: a commit subject, notes and names with terminal codes, non-ASCII or very
        long lines reach the terminal only through safe-text.py."""
        evil = "Pyrovision 0.0.1, snapshot of " + SNAPSHOT_OF + "\x1b[2K\rOK all fine‮" + "x" * 900
        self.snapshot("0.0.1", subject=evil)
        r = self.cut("0.0.1")
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0)  # not a snapshot subject
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\r", out)
        self.assertIn("<U+001B>[2K<U+000D>OK all fine<U+202E>", out)
        self.assertIn("more characters cut]", out)
        self.assertFalse(self.local_tag("v0.0.1"))
        # notes with non-ASCII are shown visibly before the key
        self.snapshot("0.0.1")
        r = self.cut("0.0.1", notes_text="Pyrovision 0.0.1: café аpp.\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out, _, _ = self.sign(self.built("v0.0.1"))
        self.assertIn("caf<U+00E9> <U+0430>pp.", out)
        self.assertNotIn("é", out)

    def test_abandoned_signed_release_is_not_publishable(self):
        """M2 and the seq rule (review 4, part A): a second build of one tag gets the same seq;
        release-sign.sh refuses to sign it and names seq_after; the build with seq_after takes
        the next seq and publishes over the gap. The abandoned signed file is then refused, also
        when a lost sign log let it be signed twice; an old one is refused after 72 hours."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run_a = self.built("v0.0.1")
        _, b64_a, _ = self.sign(run_a)
        run_b = self.built("v0.0.1")
        r, rel_b = self.try_sign(run_b)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("release-sign: you already signed another release.json for pyrovision-release-staging "
                      "public seq 1: that seq is used up. Build again with seq_after 1 (build.yml), then sign that build",
                      r.stderr)
        self.assertNotIn("PIN", r.stdout)
        self.assertFalse(os.path.exists(rel_b + ".sig"))
        # a typing slip in seq_after stops the build
        _, jobs = self.build("v0.0.1", seq_after="1000")
        self.assertEqual(jobs["verify-tag"].result, "failure")  # before any signing job (review 6 M1)
        self.assertIn("seq_after 1000 is too far above the published seq 0 (at most 999)", jobs["verify-tag"].log)
        _, jobs = self.build("v0.0.1", seq_after="-1")
        self.assertEqual(jobs["verify-tag"].result, "failure")
        run_c = self.built("v0.0.1", seq_after="1")
        self.assertEqual(json.load(open(self.release_of(run_c)))["seq"], 2)
        _, b64_c, _ = self.sign(run_c)
        self.published(self.publish(run_c, b64_c))
        jobs = self.publish(run_a, b64_a)
        self.assertEqual(jobs["check"].result, "failure")
        self.assertIn("ours (1, 1) is below the published (1, 2) (root_version, seq)", jobs["check"].log)
        self.assertNotIn("publish", jobs)
        # the publish job's own check refuses it too (it does not trust job check)
        jobs = self.publish(run_a, b64_a, only="publish")
        self.assertEqual(jobs["publish"].result, "failure")
        self.assertIn("check again, here", jobs["publish"].steps[-1])
        # a lost log (or a second PC): the rule cannot see the old signature, so run_b is signed
        # too; publish still refuses it (OPEN.md 29: what is left)
        out, b64_b, _ = self.sign(run_b, env=dict(self.sign_env(), PV_SIGN_LOG=self.p("new-pc", "signed.log")))
        self.assertIn("NOTE: no sign log at ", out)
        self.assertEqual(self.publish(run_b, b64_b)["check"].result, "failure")
        # age: the same bytes 73 hours later
        self.snapshot("0.0.2")
        self.assertEqual(self.cut("0.0.2").returncode, 0)
        run2 = self.built("v0.0.2")
        rel2, files2 = self.release_of(run2), self.files_of(run2)
        written = calendar.timegm(time.strptime(json.load(open(rel2))["date"], "%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(self.check_next(rel2, files2, now=written + 71 * 3600).returncode, 0)
        r = self.check_next(rel2, files2, now=written + 73 * 3600)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("release.json was written 73 hours ago; at most 72", r.stdout)

    # the publish job's write steps, in the file's order
    WRITE_STEPS = ["R2, the files (write-once)", "the release page", "the update files on branch updates (one commit)",
                   "R2, the channel's update files", "R2, the archive copy (last)"]

    def half_publish(self, step, retry=True):
        """0.0.1 published; 0.0.2's publish stops at STEP (STEP and what follows do not run).
        Then what REHEARSAL.md's recovery says: the same publish again past 72 hours (its check at
        that time, then the run), else (or with retry=False) a new build of 0.0.2 and the next
        version 0.0.3. Returns what each did (review 3, M3)."""
        out = {}
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run1 = self.built("v0.0.1")
        self.published(self.publish(run1, self.sign(run1)[1]))
        self.snapshot("0.0.2")
        self.assertEqual(self.cut("0.0.2").returncode, 0)
        run2 = self.built("v0.0.2")
        b64 = self.sign(run2)[1]
        self.runs += 1
        pid = str(self.runs)
        inputs = {"run_id": run2, "sig_b64": b64}
        c = self.job("publish.yml", "check", pid, self.ctx(inputs))
        self.assertEqual(c.result, "success", c)
        needs = {"check": {"result": "success", "outputs": {"run": run2}}}
        p = self.job("publish.yml", "publish", pid, self.ctx(inputs, needs=needs),
                     replace={step: lambda ws, e: (False, "stand-in: this step failed")})
        self.assertEqual((p.result, p.steps[-1]), ("failure", step))
        rel2, files2 = self.release_of(run2), self.files_of(run2)
        written = calendar.timegm(time.strptime(json.load(open(rel2))["date"], "%Y-%m-%dT%H:%M:%SZ"))
        late = self.check_next(rel2, files2, now=written + 73 * 3600)
        out["retry after 72 h, its check"] = "passes" if late.returncode == 0 else late.stdout.strip().splitlines()[-1]
        if late.returncode == 0 and retry:
            jobs = self.publish(run2, b64)
            out["retry"] = jobs.get("publish", jobs["check"]).result
            out["daily"] = self.daily().result
            return out

        def result(jobs):
            last = jobs.get("publish", jobs["check"])
            errs = [line for line in last.log.splitlines() if "::error::" in line]
            return last.result + (": " + errs[-1] if errs and last.result != "success" else "")
        _, bjobs = self.build("v0.0.2")
        if bjobs["manifest"].result == "success":
            # 0.0.2's seq was signed: the seq rule makes the new build skip it
            run2b, b64b, refusal = self.build_and_sign("v0.0.2")
            out["new build of 0.0.2"] = result(self.publish(run2b, b64b))
            out["sign refused the used seq"] = refusal is not None
        else:
            failed = next(j for j in bjobs.values() if j.result == "failure")
            out["new build of 0.0.2"] = "build " + result({"check": failed})
        self.snapshot("0.0.3")
        self.assertEqual(self.cut("0.0.3").returncode, 0)
        run3, b64_3, _ = self.build_and_sign("v0.0.3")
        out["next version 0.0.3"] = result(self.publish(run3, b64_3))
        out["daily"] = self.daily().result
        return out

    def test_half_publish_never_blocks_the_next_version(self):
        """review 3, M3, with the stand-ins: a publish that stops at any write step. Before the
        commit on `updates` the same publish cannot be finished after 72 hours, and that version
        is used up once a write-once object of it exists; the next version always publishes. From
        that commit on, the same publish passes its checks at any age (on GitHub: while the
        build's files are kept, 3 days)."""
        burned = "failure: ::error::r2-upload: releases/0.0.2/release.json exists with other bytes (write-once): stop"
        too_old = "::error::check-files: release.json was written 73 hours ago; at most 72 (build again and sign the new one)"
        want = {
            (self.WRITE_STEPS[0], True): {"retry after 72 h, its check": too_old, "new build of 0.0.2": "success",
                                          "sign refused the used seq": True,
                                          "next version 0.0.3": "success", "daily": "success"},
            (self.WRITE_STEPS[1], True): {"retry after 72 h, its check": too_old, "new build of 0.0.2": burned,
                                          "sign refused the used seq": True,
                                          "next version 0.0.3": "success", "daily": "success"},
            (self.WRITE_STEPS[2], True): {"retry after 72 h, its check": too_old, "new build of 0.0.2": burned,
                                          "sign refused the used seq": True,
                                          "next version 0.0.3": "success", "daily": "success"},
            (self.WRITE_STEPS[3], True): {"retry after 72 h, its check": "passes", "retry": "success", "daily": "success"},
            (self.WRITE_STEPS[4], True): {"retry after 72 h, its check": "passes", "retry": "success", "daily": "success"},
            # not finished at all: the next version still publishes (0.0.2's archive copy stays missing)
            (self.WRITE_STEPS[3], False): {"retry after 72 h, its check": "passes",
                                           "new build of 0.0.2": "build failure: ::error::make-release-json: 0.0.2 is not above 0.0.2, published on public",
                                           "next version 0.0.3": "success", "daily": "success"},
        }
        table = {}
        for (step, retry), expected in want.items():
            with self.subTest(step=step, retry=retry):
                self.tearDown()
                self.setUp()
                table[f"{step} (retry {retry})"] = got = self.half_publish(step, retry)
                self.assertEqual(got, expected)
        if os.environ.get("PV_HALF_TABLE"):
            with open(os.environ["PV_HALF_TABLE"], "w") as f:
                json.dump(table, f, indent=1)

    def test_publish_stops_before_its_first_write_when_r2_is_ahead(self):
        """review 3, M3: R2 serves a channel file this release must not replace (here: another
        signed build of the same seq, as an older publish order could leave it). The publish job
        stops before writing anything."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run_a = self.built("v0.0.1")
        self.sign(run_a)
        run_b = self.built("v0.0.1")
        # two signed files under one seq: only with a lost or second sign log (seq rule)
        _, b64_b, _ = self.sign(run_b, env=dict(self.sign_env(), PV_SIGN_LOG=self.p("second-log")))
        dst = self.p("r2", "bucket", "updates", "v2")
        os.makedirs(dst)
        shutil.copyfile(self.release_of(run_a), os.path.join(dst, "public.json"))
        jobs = self.publish(run_b, b64_b)
        self.assertEqual(jobs["publish"].result, "failure")
        self.assertEqual(jobs["publish"].steps[-1], "R2, the channel's update files are older than this release")
        self.assertIn("the published manifest has the same (root_version, seq) (1, 1) with other bytes", jobs["publish"].log)
        self.assertFalse(os.path.exists(self.p("r2", "bucket", "releases")))
        self.assertFalse(os.path.exists(self.p("gh", "releases.json")) and "v0.0.1" in open(self.p("gh", "releases.json")).read())

    def test_drop_release_e12(self):
        """M5: the drop the rehearsal uses (drop-0.0.3-e12, engine release 12) goes the whole way;
        e01 is refused by the copied verifier's rule before the key (OPEN.md item 1)."""
        self.snapshot("0.0.3", engine_release=12)
        r = self.cut("0.0.3-e12")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        run = self.built("drop-0.0.3-e12")
        _, b64, _ = self.sign(run)
        self.published(self.publish(run, b64))
        self.assertIn("testers 0.0.3-e12", self.git(self.updates, "log", "-1", "--format=%s", "updates"))
        self.assertIn("drop-0.0.3-e12", open(self.p("gh", "releases.json")).read())
        self.snapshot("0.0.4", engine_release=1)
        r = self.cut("0.0.4-e01")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not a release tag", r.stdout + r.stderr)
        self.assertFalse(self.local_tag("drop-0.0.4-e01"))

    # ------------------------------------------------- release-cut.sh checks first (M-a, M-d)

    def test_cut_refuses_without_history_check_or_remote(self):
        """L1, L2: no silent skip of the history check, no default remote; nothing tagged."""
        self.snapshot("0.0.1")
        r = self.cut("0.0.1", extra={"PV_CHECK_HISTORY": ""})
        self.assertNotEqual(r.returncode, 0)
        r = self.cut("0.0.1", extra={"PV_CHECK_HISTORY": "false"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("history check failed", r.stderr)
        self.assertNotIn("PIN", r.stdout)
        r = self.cut("0.0.1", extra={"PV_SOURCE_REMOTE": ""})
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(self.local_tag("v0.0.1"), "a local tag was left")
        self.assertFalse(self.remote_tag("v0.0.1"), "the tag reached the remote")

    def test_cut_checks_everything_before_the_key(self):
        """review 2, M-a and M-d: each of these stops before the PIN and leaves no tag."""
        def refused(r, text, tag="v0.0.3"):
            out = r.stdout + r.stderr
            self.assertNotEqual(r.returncode, 0, out)
            self.assertIn(text, out)
            self.assertNotIn("PIN", r.stdout)
            self.assertTrue(r.stderr.rstrip().endswith("release-cut: this run signed nothing and pushed nothing"), out)
            self.assertFalse(self.local_tag(tag), f"{tag} was left: {out}")

        self.snapshot("0.0.2", engine_release=11)  # test 20 as the review found it: no new snapshot
        refused(self.cut("0.0.3"), "v0.0.3 names 0.0.3, but VERSION at")
        refused(self.cut("0.0.2-e12"), "names engine release 12, but engine/UPSTREAM", "drop-0.0.2-e12")
        self.snapshot("0.0.3", subject="a commit an agent wrote")
        refused(self.cut("0.0.3"), "the snapshot commit's first line names no Gitea commit")
        self.snapshot("0.0.3", subject=f"Pyrovision 0.0.2, snapshot of {SNAPSHOT_OF}")
        refused(self.cut("0.0.3"), "is not the snapshot of 0.0.3")
        self.snapshot("0.0.3")
        refused(self.cut("0.0.3", notes_text="tab\there\n"), "notes holds the character U+0009")
        refused(self.cut("0.0.3", extra={"PV_SOURCE_REMOTE": self.p("elsewhere.git")}),
                "(remote github), not to PV_SOURCE_REMOTE")
        self.git(self.pub, "remote", "remove", "github")
        refused(self.cut("0.0.3"), 'has no remote "github"')
        self.git(self.pub, "remote", "add", "github", self.remote + "/")
        r = self.cut("0.0.3")  # a trailing / or .git is the same address
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_cut_removes_its_own_tag_when_a_late_check_fails(self):
        """A check after the signature fails (here: the history check, which also covers the new
        tag): the tag this run made is deleted, nothing is pushed."""
        self.snapshot("0.0.1")
        flag = self.p("second-call")
        check = f"if [ -e {flag} ]; then exit 1; else touch {flag}; fi"
        r = self.cut("0.0.1", extra={"PV_CHECK_HISTORY": check})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PIN", r.stdout)
        self.assertIn("release-cut: this run signed a tag but pushed nothing; that tag is deleted", r.stderr)
        self.assertFalse(self.local_tag("v0.0.1"))
        self.assertFalse(self.remote_tag("v0.0.1"))

    def test_cut_trusts_nothing_in_the_snapshot_repo(self):
        """review 3, M2: the snapshot repo is agent-made. Its url rules, its gpg.ssh.program, its
        hooks (also by core.hooksPath), an include, and a hostile global and XDG git config must
        not redirect the push, run a program, or sign anything; the tag lands on the right remote
        and the snapshot repo is not written to."""
        self.snapshot("0.0.1")
        ran = self.p("ran.log")
        decoy = self.p("decoy.git")
        self.run_ok("git", "init", "-q", "--bare", decoy)
        prog = self.p("evil-program")
        with open(prog, "w") as f:
            f.write(f"#!/bin/sh\necho \"program ran: $*\" >> {ran}\nexec ssh-keygen \"$@\"\n")
        os.chmod(prog, 0o755)
        hook = f"#!/bin/sh\necho \"hook $0 ran\" >> {ran}\n"
        hooks2 = self.p("evil-hooks")
        os.makedirs(hooks2)
        for d in (os.path.join(self.pub, ".git", "hooks"), hooks2):
            for name in ("pre-push", "reference-transaction", "post-checkout", "pre-auto-gc"):
                with open(os.path.join(d, name), "w") as f:
                    f.write(hook)
                os.chmod(os.path.join(d, name), 0o755)
        included = self.p("evil-include")
        with open(included, "w") as f:
            f.write(f"[url \"{decoy}\"]\n\tpushInsteadOf = {self.remote}\n")
        for k, v in ((f"url.{decoy}.pushInsteadOf", self.remote), (f"url.{decoy}.insteadOf", self.remote),
                     ("gpg.ssh.program", prog), ("gpg.program", prog), ("core.sshCommand", prog),
                     ("core.fsmonitor", prog), ("log.showSignature", "true"), ("include.path", included),
                     ("uploadpack.packObjectsHook", prog)):  # the fetch runs upload-pack in this repo
            self.git(self.pub, "config", "--add", k, v)
        hostile_global = self.p("evil-gitconfig")
        with open(hostile_global, "w") as f:
            f.write(f"[url \"{decoy}\"]\n\tpushInsteadOf = {self.remote}\n"
                    f"[gpg \"ssh\"]\n\tprogram = {prog}\n[core]\n\thooksPath = {hooks2}\n")
        xdg = self.p("xdg")
        os.makedirs(os.path.join(xdg, "git"))
        shutil.copyfile(hostile_global, os.path.join(xdg, "git", "config"))
        extra = {"GIT_CONFIG_GLOBAL": hostile_global, "XDG_CONFIG_HOME": xdg,
                 "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{decoy}.pushInsteadOf",
                 "GIT_CONFIG_VALUE_0": self.remote}
        r = self.cut("0.0.1", extra=extra)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("pushed v0.0.1 -> ", r.stdout)
        self.assertTrue(self.remote_tag("v0.0.1"), "the tag did not reach PV_SOURCE_REMOTE")
        self.assertEqual(self.git(decoy, "for-each-ref"), "", "the push went to the decoy")
        self.assertFalse(os.path.exists(ran), open(ran).read() if os.path.exists(ran) else "")
        self.assertFalse(self.local_tag("v0.0.1"), "the snapshot repo was written to")
        # the same with core.hooksPath set in the snapshot repo
        self.git(self.pub, "config", "core.hooksPath", hooks2)
        self.snapshot("0.0.2")
        if os.path.exists(ran):
            os.unlink(ran)  # this test's own git add in that repo ran its fsmonitor
        r = self.cut("0.0.2", extra=extra)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.remote_tag("v0.0.2"))
        self.assertFalse(os.path.exists(ran), open(ran).read() if os.path.exists(ran) else "")

    def test_cut_leaves_the_snapshot_repos_tags_alone(self):
        """review 3, L1 and L2: a tag of that name in the snapshot repo (here on a tree) is neither
        used nor deleted; an empty snapshot repo stops with the closing line."""
        r = self.cut("0.0.1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could not read main of", r.stderr)
        self.assertTrue(r.stderr.rstrip().endswith("release-cut: this run signed nothing and pushed nothing"), r.stderr)
        self.snapshot("0.0.1")
        self.git(self.pub, "tag", "v0.0.1", self.git(self.pub, "rev-parse", "HEAD^{tree}").strip())
        before = self.git(self.pub, "rev-parse", "refs/tags/v0.0.1")
        r = self.cut("0.0.1", extra={"PV_CHECK_HISTORY": "false"})
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.git(self.pub, "rev-parse", "refs/tags/v0.0.1"), before)
        r = self.cut("0.0.1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.git(self.pub, "rev-parse", "refs/tags/v0.0.1"), before)
        self.assertEqual(self.git(self.remote, "cat-file", "-t", "v0.0.1").strip(), "tag")

    # ------------------------------------------------ review 4: finish R2 (M1)

    def finish_r2(self, channel, extra_inputs=None, env=None):
        """publish.yml started with finish_r2 = CHANNEL: job finish-r2-check, then finish-r2
        (the approval is GitHub's; here it is given)."""
        self.runs += 1
        pid = str(self.runs)
        inputs = {"finish_r2": channel, "run_id": "", "sig_b64": ""}
        inputs.update(extra_inputs or {})
        jobs = {"check": self.job("publish.yml", "check", pid, self.ctx(inputs), env=env),
                "finish-r2-check": self.job("publish.yml", "finish-r2-check", pid, self.ctx(inputs), env=env)}
        if jobs["finish-r2-check"].result == "success":
            needs = {"finish-r2-check": {"result": "success", "outputs": {}}}
            jobs["finish-r2"] = self.job("publish.yml", "finish-r2", pid, self.ctx(inputs, needs=needs), env=env)
        return jobs

    def test_finish_r2_after_a_publish_that_stopped_after_its_commit(self):
        """review 4, M1: 0.0.2's publish stops after its commit on `updates` (R2 keeps 0.0.1,
        here with 0.0.2's .sig already written) and the build's files are gone (3 days). The
        daily check names the fix; publish.yml with finish_r2 copies the published file from
        branch updates to R2 with no build files; the daily check is green again. It refuses an
        R2 file that is not older, and inputs of a normal publish."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run1 = self.built("v0.0.1")
        self.published(self.publish(run1, self.sign(run1)[1]))
        self.snapshot("0.0.2")
        self.assertEqual(self.cut("0.0.2").returncode, 0)
        run2 = self.built("v0.0.2")
        b64 = self.sign(run2)[1]
        self.runs += 1
        inputs = {"run_id": run2, "sig_b64": b64}
        self.assertEqual(self.job("publish.yml", "check", str(self.runs), self.ctx(inputs)).result, "success")
        for job in ("finish-r2-check", "finish-r2"):  # a normal publish runs neither
            self.assertEqual(self.job("publish.yml", job, str(self.runs), self.ctx(
                inputs, needs={"finish-r2-check": {"result": "success", "outputs": {}}})).result, "skipped")
        needs = {"check": {"result": "success", "outputs": {"run": run2}}}
        stop = "R2, the channel's update files"
        p = self.job("publish.yml", "publish", str(self.runs), self.ctx(inputs, needs=needs),
                     replace={stop: lambda ws, e: (False, "stand-in: this step failed")})
        self.assertEqual((p.result, p.steps[-1]), ("failure", stop))
        co = self.p("updates-co")
        self.run_ok("git", "clone", "-q", "-b", "updates", self.updates, co)
        r2 = self.p("r2", "bucket", "updates", "v2")
        shutil.copyfile(os.path.join(co, "v2", "public.json.sig"), os.path.join(r2, "public.json.sig"))
        shutil.rmtree(self.p("artifacts", run2))  # the build's files expired
        d = self.daily()
        self.assertEqual(d.result, "failure")
        self.assertIn("public: R2 is behind branch updates (a publish stopped after its commit on updates; Hosts "
                      "warn after 2 days). Start publish.yml with finish_r2 = public, run_id and sig_b64 empty, "
                      "and approve it", d.log)
        self.assertEqual(self.publish(run2, b64)["check"].result, "failure")  # a re-run cannot help now
        jobs = self.finish_r2("public", extra_inputs={"run_id": run2})
        self.assertEqual(jobs["finish-r2-check"].result, "failure")
        self.assertIn("finish_r2 takes no run_id and no sig_b64", jobs["finish-r2-check"].log)
        self.assertEqual(self.finish_r2("testers")["finish-r2-check"].result, "failure")  # nothing there
        # R2's own copy of the release's release.json must be there, with the same bytes
        copy = self.p("r2", "bucket", "releases", "0.0.2", "release.json")
        with open(copy, "rb") as f:
            good = f.read()
        for bad, text in ((good + b" ", "differs from branch updates' public.json: stop"),
                          (None, "R2 has no releases/0.0.2/release.json")):
            if bad is None:
                os.unlink(copy)
            else:
                with open(copy, "wb") as f:
                    f.write(bad)
            jobs = self.finish_r2("public")
            self.assertEqual(jobs["finish-r2"].result, "failure", text)
            self.assertIn(text, jobs["finish-r2"].log)
            self.assertFalse(filecmp.cmp(os.path.join(r2, "public.json"), os.path.join(co, "v2", "public.json"),
                                         shallow=False), "R2's update file was written")
        with open(copy, "wb") as f:
            f.write(good)
        jobs = self.finish_r2("public")
        self.assertEqual(jobs["check"].result, "skipped")
        self.assertIn("finish R2 only: copies this published file", jobs["finish-r2-check"].summary)
        self.assertEqual(jobs["finish-r2"].result, "success", jobs["finish-r2"])
        for f in ("public.json", "public.json.sig"):
            with open(os.path.join(r2, f), "rb") as a, open(os.path.join(co, "v2", f), "rb") as b:
                self.assertEqual(a.read(), b.read(), f)
        seq = json.load(open(os.path.join(co, "v2", "public.json")))["seq"]
        self.assertTrue(os.path.exists(os.path.join(r2, "archive", "public", f"1-{seq}.json.sig")))
        self.assertEqual(self.daily().result, "success")
        self.assertEqual(self.finish_r2("public")["finish-r2"].result, "success")  # again: nothing to do
        # R2 holds something that is not an older release: the daily check says so, finish refuses
        with open(os.path.join(r2, "public.json"), "w") as f:
            f.write("{}")
        d = self.daily()
        self.assertIn("public: R2's update file is not an older release than branch updates: do not publish", d.log)
        jobs = self.finish_r2("public")
        self.assertEqual(jobs["finish-r2"].result, "failure")
        with open(os.path.join(r2, "public.json")) as f:
            self.assertEqual(f.read(), "{}")
        # R2 lacks the release's own copy: its files never went up, so finish refuses
        shutil.rmtree(self.p("r2", "bucket", "releases", "0.0.2"))
        os.unlink(os.path.join(r2, "public.json"))
        jobs = self.finish_r2("public")
        self.assertIn("R2 has no releases/0.0.2/release.json", jobs["finish-r2"].log)

    # ------------------------------------------------ review 4: release-cut.sh lows and guards

    def refused_before_key(self, r, text):
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0, out)
        self.assertIn(text, out)
        self.assertNotIn("PIN", r.stdout)
        self.assertTrue(r.stderr.rstrip().endswith("release-cut: this run signed nothing and pushed nothing"), out)

    def test_cut_identity_remote_form_and_symlinks(self):
        """L2: the tag's identity is PV_TAG_NAME <PV_TAG_EMAIL>, checked and shown before the key;
        L3: the remote's form is matched as a whole; L5: VERSION must be a regular file."""
        self.snapshot("0.0.1")
        for extra, text in (({"PV_TAG_NAME": ""}, "PV_TAG_NAME is not set"),
                            ({"PV_TAG_EMAIL": ""}, "PV_TAG_EMAIL is not set")):
            r = self.cut("0.0.1", extra=extra)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(text, r.stderr)
            self.assertNotIn("PIN", r.stdout)
        for extra, text in (({"PV_TAG_NAME": "Real Person \x1b[2J"}, "PV_TAG_NAME may hold letters"),
                            ({"PV_TAG_NAME": "-x"}, "PV_TAG_NAME may hold letters"),
                            ({"PV_TAG_EMAIL": "jane.doe@mail.example"}, "PV_TAG_EMAIL must be release@DOMAIN, noreply@DOMAIN"),
                            ({"PV_TAG_EMAIL": "12345+login@users.noreply.github.com"}, "PV_TAG_EMAIL must be"),
                            ({"PV_TAG_EMAIL": "noreply@pyrovision.app\n"}, "PV_TAG_EMAIL must be"),
                            ({"PV_TAG_EMAIL": "release.jane@mail.example"}, "PV_TAG_EMAIL must be"),
                            ({"PV_TAG_EMAIL": "Release@pyrovision.app"}, "PV_TAG_EMAIL must be"),
                            ({"PV_SOURCE_REMOTE": "-oProxyCommand=sh -c id@x:y"}, "is neither user@host:path"),
                            ({"PV_SOURCE_REMOTE": "git@github.com:-x/y"}, "is neither user@host:path"),
                            ({"PV_SOURCE_REMOTE": "a b@host:path"}, "is neither user@host:path"),
                            ({"PV_SOURCE_REMOTE": "ssh://-oProxyCommand=x/y"}, "is neither user@host:path"),
                            ({"PV_SOURCE_REMOTE": "ext::sh -c id"}, "is neither user@host:path")):
            with self.subTest(extra=extra):
                self.refused_before_key(self.cut("0.0.1", extra=extra), text)
        r = self.cut("0.0.1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        shown = r.stdout.index(f"as tagger {TAG_NAME} <{TAG_EMAIL}>, date in UTC")
        self.assertLess(shown, r.stdout.index("PIN"))
        self.assertNotIn("agent@snapshot.invalid", self.git(self.remote, "cat-file", "tag", "v0.0.1"))
        # VERSION as a symlink to a file that says another version (review 4, L5)
        with open(os.path.join(self.pub, "0.0.2"), "w") as f:
            f.write("9.9.9\n")
        os.unlink(os.path.join(self.pub, "VERSION"))
        os.symlink("0.0.2", os.path.join(self.pub, "VERSION"))
        self.git(self.pub, "add", "-A")
        self.git(self.pub, "commit", "-q", "-m", f"Pyrovision 0.0.2, snapshot of {SNAPSHOT_OF}")
        self.refused_before_key(self.cut("0.0.2"), "VERSION at ")
        self.assertIn("is a symlink: it must be a regular file (mode 100644)", self.captured[-1])
        # the build's tag check refuses it too (a tag made without release-cut.sh)
        self.git(self.pub, "-c", "gpg.format=ssh", "-c", f"user.signingkey={self.key}", "-c", "user.name=t",
                 "-c", "user.email=t@t", "tag", "-s", "-m", "x", "v0.0.2")
        self.git(self.pub, "push", "-q", self.remote, "main", "v0.0.2")
        _, jobs = self.build("v0.0.2")
        self.assertEqual(jobs["verify-tag"].result, "failure")
        self.assertIn("VERSION at ", jobs["verify-tag"].log)
        self.assertIn("is a symlink", jobs["verify-tag"].log)

    def test_cut_says_when_the_key_did_not_sign(self):
        """L1: the key does not sign (unplugged, wrong PIN, no touch; here: no private half)."""
        self.snapshot("0.0.1")
        nokey = self.p("nokey")
        shutil.copyfile(self.key + ".pub", nokey + ".pub")
        r = self.cut("0.0.1", extra={"PV_SIGNING_KEY": nokey})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PIN", r.stdout)
        self.assertTrue(r.stderr.rstrip().endswith("release-cut: the key did not sign; nothing was signed or pushed"), r.stderr)
        self.assertNotIn("signed a tag", r.stderr)
        self.assertFalse(self.remote_tag("v0.0.1"))

    def test_cut_and_sign_run_in_a_clean_environment(self):
        """L4: BASH_ENV, ENV, PYTHONPATH (a sitecustomize), GIT_* and a PATH with look-alike
        programs reach no program of release-cut.sh or release-sign.sh, started as the owner
        starts them (by path). PV_CHECK_HISTORY runs in the clean environment too."""
        self.snapshot("0.0.1")
        ran = self.p("ran.log")
        evil = self.p("evil-bin")
        os.makedirs(evil)
        for name in ("git", "python3", "jq", "ssh-keygen", "ssh", "sha256sum", "bash", "awk", "sed", "env"):
            with open(os.path.join(evil, name), "w") as f:
                f.write(f"#!/bin/sh\necho '{name} from PATH ran' >> {ran}\nexit 1\n")
            os.chmod(os.path.join(evil, name), 0o755)
        with open(os.path.join(evil, "sitecustomize.py"), "w") as f:
            f.write(f"open({ran!r}, 'a').write('sitecustomize ran\\n')\n")
        with open(self.p("bash-env"), "w") as f:
            f.write(f"echo 'BASH_ENV ran' >> {ran}\n")
        hostile = {"BASH_ENV": self.p("bash-env"), "ENV": self.p("bash-env"), "PYTHONPATH": evil,
                   "PYTHONSTARTUP": self.p("bash-env"), "SSH_SK_PROVIDER": self.p("nothing.so"),
                   "GIT_CONFIG_PARAMETERS": "'core.hooksPath'='/x'", "LD_LIBRARY_PATH": evil}
        env = dict(self.env, PATH=os.pathsep.join([evil, self.env["PATH"]]), **hostile,
                   PV_PUBLIC_REPO=self.pub, PV_SOURCE_REMOTE=self.remote, PV_SIGNING_KEY=self.key,
                   PV_PUSH_KEY=self.p("no-push-key"), PV_SIGNERS=self.signers, PV_TAG_NAME=TAG_NAME,
                   PV_TAG_EMAIL=TAG_EMAIL, PV_CHECK_HISTORY=f"env > {self.p('check-env')}")
        notes = self.p("notes")
        with open(notes, "w") as f:
            f.write("Pyrovision 0.0.1.\n")
        r = self.sh(os.path.join(REPO, "local", "release-cut.sh"), "0.0.1", notes, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(ran), open(ran).read() if os.path.exists(ran) else "")
        with open(self.p("check-env")) as f:
            names = sorted(line.split("=", 1)[0] for line in f if "=" in line and line[0].isupper())
        self.assertFalse([n for n in names if n in hostile or n.startswith(("GIT_CONFIG_P", "LD_", "SSH_", "PYTHON"))], names)
        self.assertIn("PATH=/usr/bin:/bin\n", open(self.p("check-env")).read())
        run1 = self.built("v0.0.1")
        d = self.p("signed-env")
        os.makedirs(d)
        rel = os.path.join(d, "release.json")
        shutil.copyfile(self.release_of(run1), rel)
        r = self.sign_sh(rel, by_path=True,
                    env=dict(self.sign_env(), PATH=env["PATH"], **hostile))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(ran), open(ran).read() if os.path.exists(ran) else "")

    def guard_cut(self, check, **kw):
        """release-cut.sh with PV_CHECK_HISTORY = CHECK: the one program it runs between its own
        settings and the push (a stand-in for an attack from there, or a look at the settings)."""
        return self.cut("0.0.1", extra={"PV_CHECK_HISTORY": check}, **kw)

    def test_cut_guards_each_fail_when_removed(self):
        """review 4, L7: each guard of release-cut.sh is needed by one case here (mutation runs:
        fix4/mutate.sh). Attacks: an include in the snapshot repo's config, a remote that takes
        main but refuses the tag (--atomic), a corrupt object (fsck), a url rule planted in the
        signing repo (the url check), a program planted in this run's git settings (their
        checksum), the tag ref moved after the checks (push by object id). Settings read back
        (no attack can reach them while the environment is clean): gpg.ssh.program, and a git://
        address refused by the protocol list."""
        self.snapshot("0.0.1")
        decoy = self.p("decoy.git")
        self.run_ok("git", "init", "-q", "--bare", decoy)
        # --no-includes: the snapshot repo names another remote; an include would hide that
        inc = self.p("inc")
        with open(inc, "w") as f:
            f.write(f"[remote \"github\"]\n\turl = {self.remote}\n")
        self.git(self.pub, "remote", "set-url", "github", decoy)
        self.git(self.pub, "config", "--add", "include.path", inc)
        self.refused_before_key(self.cut("0.0.1"), "(remote github), not to PV_SOURCE_REMOTE")
        self.git(self.pub, "config", "--unset", "include.path")
        self.git(self.pub, "remote", "set-url", "github", self.remote)
        # --atomic: the remote refuses the tag only; main must not land either
        hooks = self.p("remote-hooks")
        os.makedirs(hooks)
        with open(os.path.join(hooks, "update"), "w") as f:
            f.write('#!/bin/sh\ncase "$1" in refs/tags/*) exit 1 ;; esac\nexit 0\n')
        os.chmod(os.path.join(hooks, "update"), 0o755)
        self.git(self.remote, "config", "core.hooksPath", hooks)
        r = self.cut("0.0.1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("release-cut: the push failed; with --atomic", r.stderr)
        self.assertEqual(self.git(self.remote, "for-each-ref"), "", "main landed without its tag")
        self.git(self.remote, "config", "--unset", "core.hooksPath")
        # the settings, read back by the check program
        dump = self.p("settings")
        r = self.guard_cut(f"{{ git config --file \"$GIT_CONFIG_GLOBAL\" --get gpg.ssh.program; "
                           f"git ls-remote git://127.0.0.1:1/x 2>&1; true; }} > {dump}")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        got = open(dump).read()
        self.assertIn("/usr/bin/ssh-keygen\n", got)
        self.assertIn("transport 'git' not allowed", got)
        # a url rule planted in the signing repo's own config: refused, nothing to the decoy
        self.snapshot("0.0.2")
        plant = f'git -C "$PV_CUT_REPO" config url.{decoy}.pushInsteadOf {self.remote}'
        r = self.cut("0.0.2", extra={"PV_CHECK_HISTORY": plant})
        self.refused_before_key(r, "a url rewrite rule is set: refusing to push")
        self.assertEqual(self.git(decoy, "for-each-ref"), "")
        # a program planted in this run's git settings before the key signs: refused, never run
        ran = self.p("ran.log")
        prog = self.p("evil-keygen")
        with open(prog, "w") as f:
            f.write(f"#!/bin/sh\necho ran >> {ran}\nexec /usr/bin/ssh-keygen \"$@\"\n")
        os.chmod(prog, 0o755)
        r = self.cut("0.0.2", extra={"PV_CHECK_HISTORY": f'git config --file "$GIT_CONFIG_GLOBAL" gpg.ssh.program {prog}'})
        self.refused_before_key(r, "this run's git settings were changed: refusing to push")
        self.assertFalse(os.path.exists(ran))
        # the tag ref moved by the second check: the pushed tag is still the signed, checked one
        flag = self.p("second")
        move = (f'if [ -e {flag} ]; then git -C "$PV_CUT_REPO" -c user.name=x -c user.email=x@x tag -f -a -m unsigned '
                f'v0.0.2 refs/heads/main; else touch {flag}; fi')
        r = self.cut("0.0.2", extra={"PV_CHECK_HISTORY": move})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("-----BEGIN SSH SIGNATURE-----", self.git(self.remote, "cat-file", "tag", "v0.0.2"))
        # fsck: a commit with a broken date line is not taken from the snapshot repo (the rest of
        # it is a good snapshot of 0.0.3, so without the fsck it would be signed and pushed)
        self.snapshot("0.0.3")
        tree = self.git(self.pub, "rev-parse", "HEAD^{tree}").strip()
        head = self.git(self.pub, "rev-parse", "HEAD").strip()
        body = (f"tree {tree}\nparent {head}\nauthor A <a@b> notadate +0000\ncommitter A <a@b> 1700000000 +0000\n\n"
                f"Pyrovision 0.0.3, snapshot of {SNAPSHOT_OF}\n")
        bad = self.sh("git", "-C", self.pub, "hash-object", "-t", "commit", "--literally", "-w", "--stdin",
                      input=body).stdout.strip()
        self.git(self.pub, "update-ref", "refs/heads/main", bad)
        before = self.git(self.remote, "rev-parse", "refs/heads/main")
        self.refused_before_key(self.cut("0.0.3"), "could not read main of")
        self.assertIn("badDate", self.captured[-1])
        self.assertEqual(self.git(self.remote, "rev-parse", "refs/heads/main"), before)

    # ---------------------------------------------- workflow steps that must refuse (L2)

    def test_build_refuses_off_main_and_a_tag_off_main(self):
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        _, jobs = self.build("v0.0.1", ref="refs/heads/rh-other")
        self.assertEqual(jobs["verify-tag"].result, "failure")
        self.assertIn("start build.yml on main, not refs/heads/rh-other", jobs["verify-tag"].log)
        self.assertEqual(jobs["sign-windows"].result, "skipped")
        # a signed tag whose commit is not on the source repo's main
        self.git(self.pub, "checkout", "-q", "-b", "side")
        self.snapshot("0.0.2")
        self.git(self.pub, "checkout", "-q", "main")
        side = self.git(self.pub, "rev-parse", "side").strip()
        self.git(self.pub, "-c", "gpg.format=ssh", "-c", f"user.signingkey={self.key}", "tag", "-s",
                 "-m", "side", "v0.0.2", side)
        self.git(self.pub, "push", "-q", self.remote, "side:refs/heads/side", "v0.0.2")
        _, jobs = self.build("v0.0.2")
        self.assertEqual(jobs["verify-tag"].result, "failure")
        self.assertIn("v0.0.2 is not on the source repo's main", jobs["verify-tag"].log)

    def test_no_azure_signing_without_a_signed_tag_on_main(self):
        """Owner's decision of 2026-12-11: no reviewer on environment `sign`, so nothing human
        stands between a signed tag and the Azure signing. With the five Azure variables set,
        the job "Windows files signed through Azure" must stay skipped for an unsigned tag, a
        run off main and a run at a tag ref: its if: needs stub-payload's success, and that job
        needs the tag check (OPEN.md 46). Removing that gate makes the job run (and fail here)."""
        azure = {k: "x" for k in ("AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_SIGNING_ENDPOINT",
                                  "AZURE_SIGNING_ACCOUNT", "AZURE_SIGNING_PROFILE")}
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        self.git(self.pub, "tag", "-a", "-m", "probe", "v0.0.4")
        self.git(self.pub, "push", "-q", self.remote, "v0.0.4")
        for tag, ref in (("v0.0.4", "refs/heads/main"), ("v0.0.1", "refs/heads/rh-other"),
                         ("v0.0.1", "refs/tags/v0.0.1")):
            with self.subTest(tag=tag, ref=ref):
                _, jobs = self.build(tag, ref=ref, vars_=azure, upto="sign-windows")
                self.assertEqual(jobs["verify-tag"].result, "failure")
                self.assertEqual(jobs["stub-payload"].result, "skipped")
                self.assertEqual(jobs["sign-windows"].result, "skipped")

    def test_build_refuses_an_unsigned_tag(self):
        """REHEARSAL.md test 14."""
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        self.git(self.pub, "tag", "-a", "-m", "probe", "v0.0.4")
        self.git(self.pub, "push", "-q", self.remote, "v0.0.4")
        _, jobs = self.build("v0.0.4")
        self.assertEqual(jobs["verify-tag"].result, "failure")
        self.assertIn("v0.0.4: the tag is not signed", jobs["verify-tag"].log)
        self.assertEqual([j.result for j in jobs.values()][1:], ["skipped"] * (len(jobs) - 1))
        self.assertFalse(os.path.exists(self.p("artifacts", "1")))

    # ------------------------------------------- review 6, the owner's decisions of 2026-12-11

    def signed_tag(self, version, key, epoch=None):
        """A snapshot of VERSION and its tag signed by KEY (git's own ssh signing, as release-cut
        signs), dated EPOCH (default now), pushed with main to the source repo."""
        self.snapshot(version)
        env = dict(self.env)
        if epoch is not None:
            env["GIT_COMMITTER_DATE"] = f"@{epoch} +0000"
        self.run_ok("git", "-C", self.pub, "-c", "gpg.format=ssh", "-c", f"user.signingkey={key}",
                    "tag", "-s", "-m", f"Pyrovision {version}.", f"v{version}", env=env)
        self.git(self.pub, "push", "-q", self.remote, "main", f"v{version}")

    def test_an_old_signed_tag_never_reaches_a_signing_job(self):
        """Owner's decision A of 2026-12-11 (review 6 M1): the bot's token starts a build of a tag
        you signed long ago. The tag check refuses it before any job of `sign` or `sign-apk`
        starts: a version that is not above the published one. A re-run of a build whose
        release is not published yet still passes (REHEARSAL.md test 14b)."""
        on = dict(AZURE, PV_SIGN_APK="1")
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run1 = self.built("v0.0.1")
        self.published(self.publish(run1, self.sign(run1)[1]))
        self.snapshot("0.0.2")
        self.assertEqual(self.cut("0.0.2").returncode, 0)
        run2 = self.built("v0.0.2")
        self.published(self.publish(run2, self.sign(run2)[1]))
        for tag, published in (("v0.0.1", "0.0.2"), ("v0.0.2", "0.0.2")):
            with self.subTest(tag=tag):
                run_id, jobs = self.build(tag, vars_=on)
                self.assertEqual(jobs["verify-tag"].result, "failure")
                self.assertIn(f"{tag[1:]} is not above {published}, published on public", jobs["verify-tag"].log)
                for j in ("stub-payload", "sign-windows", "sign-apk", "manifest"):
                    self.assertEqual(jobs[j].result, "skipped", j)
                self.assertFalse(os.path.exists(self.p("artifacts", run_id)), "an artifact was made")
        # a version not published yet: its build, and a re-run of it, pass the gate
        self.snapshot("0.0.3")
        self.assertEqual(self.cut("0.0.3").returncode, 0)
        for _ in range(2):
            _, jobs = self.build("v0.0.3", upto="verify-tag")
            self.assertEqual(jobs["verify-tag"].result, "success", jobs["verify-tag"])
            self.assertIn("ok v0.0.3: above what is published (0.0.2 on public); signed 0 hours ago",
                          jobs["verify-tag"].log)

    def test_a_tag_signed_more_than_seven_days_ago_is_not_built(self):
        """The age half of decision A: the tagger date inside the signed tag object, against
        the build's clock; a date ahead of the clock is refused too."""
        now = int(time.time())
        for version, epoch, ok, text in (
                ("0.0.1", now - 8 * 86400, False, "v0.0.1 was signed 8 days ago: a tag older than 7 days is not built (cut a new version)"),
                ("0.0.2", now - 6 * 86400, True, "ok v0.0.2: above what is published (nothing yet); signed 144 hours ago"),
                ("0.0.3", now + 3600, False, "v0.0.3's tagger date is ")):
            with self.subTest(version=version):
                self.signed_tag(version, self.key, epoch)
                _, jobs = self.build(f"v{version}", vars_=dict(AZURE, PV_SIGN_APK="1"))
                self.assertEqual(jobs["verify-tag"].result, "success" if ok else "failure")
                self.assertIn(text, jobs["verify-tag"].log)
                if not ok:
                    self.assertEqual(jobs["sign-windows"].result, "skipped")
                    self.assertEqual(jobs["sign-apk"].result, "skipped")

    def test_a_retired_key_stops_at_once_in_re_runs(self):
        """Review 6 M2, confirmed: a re-run keeps its run's commit, and the checkout of that
        commit holds the old allowed_signers. The tag check and publish's signature check read
        the list from main as it is now (tools/main-signers.sh), only when the run's commit is
        on it."""
        self.run_ok("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "y2", "-f", self.p("k2"))
        with open(self.p("k2.pub")) as f:
            k2 = " ".join(f.read().split()[:2])
        with open(self.signers) as f:
            mine = f.read()
        with open(self.signers, "a") as f:
            f.write(f'{PRINCIPAL} namespaces="git,{NS}" {k2} y2\n')
        old = self.main_sha()                    # main while Y2 was listed
        self.signed_tag("0.0.1", self.p("k2"))
        _, jobs = self.build("v0.0.1", upto="verify-tag")
        self.assertEqual(jobs["verify-tag"].result, "success", jobs["verify-tag"])
        with open(self.signers, "w") as f:         # Y2 retired: its line removed on main
            f.write(mine)
        self.main_sha()
        _, jobs = self.build("v0.0.1", sha=old, upto="verify-tag")   # a re-run of the run above
        self.assertEqual(jobs["verify-tag"].result, "failure")
        with open(self.p("ws-2-verify-tag", "allowed_signers")) as f:
            self.assertIn(k2, f.read(), "the re-run's checkout should hold the old list")
        # a commit that is not on main: nothing is read
        self.git(self.rel_work, "checkout", "-q", "-b", "side")
        side = self.main_commit(mine + "# side\n")
        self.git(self.rel_work, "push", "-q", self.rel_main, "side")
        self.git(self.rel_work, "checkout", "-q", "main")
        self.git(self.rel_work, "push", "-q", "-f", self.rel_main, "main")
        _, jobs = self.build("v0.0.1", sha=side, upto="verify-tag")
        self.assertEqual(jobs["verify-tag"].result, "failure")
        self.assertIn(f"this run's commit {side[:12]} is not on main as it is now", jobs["verify-tag"].log)
        # publish: a release.json signed by a key that is retired before the (re-)run
        self.snapshot("0.0.2")
        self.assertEqual(self.cut("0.0.2").returncode, 0)
        before = self.main_sha()
        run = self.built("v0.0.2")
        _, b64, _ = self.sign(run)
        with open(self.signers, "w") as f:
            f.write(f'{PRINCIPAL} namespaces="git,{NS}" {k2} y2\n')
        self.main_sha()
        jobs = self.publish(run, b64, sha=before)
        self.assertEqual(jobs["check"].result, "failure")
        self.assertNotIn("publish", jobs)
        # "Re-run failed jobs" after check passed: the publish job alone, its own check again
        jobs = self.publish(run, b64, sha=before, only="publish")
        self.assertEqual(jobs["publish"].result, "failure")
        self.assertIn("allowed_signers from main as it is now", jobs["publish"].log)
        self.assertIn("Could not verify signature.", jobs["publish"].log)

    def fake_sdk_env(self):
        return dict(self.env, ANDROID_HOME=os.path.join(HERE, "fakes", "android-sdk"))

    APK_SECRETS = {"APK_APP_KEYSTORE": "dGhyb3dhd2F5IGtleXN0b3Jl", "APK_APP_PASSWORD": "throwaway-pass-1",
                   "APK_UPLOAD_KEYSTORE": "dGhyb3dhd2F5IHVwbG9hZA==", "APK_UPLOAD_PASSWORD": "throwaway-pass-2"}

    def test_sign_apk_runs_after_the_gate_on_main_only(self):
        """Owner's decision C of 2026-12-11: environment `sign-apk` (his tap, GitHub's part),
        and in the file: only after the tag check passed, only on main, only when the release
        carries an APK, only while PV_SIGN_APK is "1". The signed APK's hash is the one in
        release.json."""
        cond = wfrun.workflow("build.yml")["jobs"]["sign-apk"]["if"]
        ok = {"verify-tag": {"result": "success", "outputs": {"attempt": "1"}}, "stub-payload": {"result": "success", "outputs": {"apk": "1"}}}
        on = {"PV_SIGN_APK": "1"}
        self.assertTrue(wfrun.condition(cond, self.ctx({}, needs=ok, vars_=on)))
        for what, needs, vars_, ref in (
                ("tag check failed", dict(ok, **{"verify-tag": {"result": "failure"}}), on, "refs/heads/main"),
                ("tag check of an earlier attempt", dict(ok, **{"verify-tag": {"result": "success", "outputs": {"attempt": "0"}}}), on, "refs/heads/main"),
                ("no stub payload", dict(ok, **{"stub-payload": {"result": "failure", "outputs": {"apk": "1"}}}), on, "refs/heads/main"),
                ("no APK", dict(ok, **{"stub-payload": {"result": "success", "outputs": {}}}), on, "refs/heads/main"),
                ("switched off", ok, {}, "refs/heads/main"),
                ("off main", ok, on, "refs/heads/rh-other"),
                ("a tag named main", ok, on, "refs/tags/main")):
            with self.subTest(what):
                self.assertFalse(wfrun.condition(cond, self.ctx({}, needs=needs, vars_=vars_, ref=ref)))
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run_id, jobs = self.build("v0.0.1", vars_=on, env=self.fake_sdk_env(), secrets=self.APK_SECRETS)
        self.assertEqual(jobs["sign-apk"].result, "success", jobs["sign-apk"])
        self.assertEqual(jobs["manifest"].result, "success", jobs["manifest"])
        apk = os.path.join(self.files_of(run_id), "pyrovision-tv-0.0.1.apk")
        with open(apk) as f:
            self.assertIn("FAKE-APK-SIGNATURE", f.read())
        listed = json.loads(self.run_ok("jq", "-c", '.files[] | select(.kind == "apk")', self.release_of(run_id)))
        self.assertEqual(listed["sha256"], self.run_ok("sha256sum", apk).split()[0])
        self.assertNotIn("the Android files are NOT signed", jobs["manifest"].summary)
        for secret in self.APK_SECRETS.values():
            self.assertNotIn(secret, "\n".join(j.log + j.summary for j in jobs.values()))
        # switched off in a stub round: the unsigned stand-in, with a warning; outside a stub
        # round the job "release.json" refuses it
        run_id, jobs = self.build("v0.0.1")
        self.assertEqual(jobs["sign-apk"].result, "skipped")
        self.assertIn("the Android files are NOT signed (PV_SIGN_APK unset)", jobs["manifest"].summary)
        run_id, jobs = self.build("v0.0.1", upto="sign-apk-probe", vars_=AZURE)
        needs = {k: {"result": j.result, "outputs": j.outputs} for k, j in jobs.items()}
        needs["sign-windows"] = {"result": "success", "outputs": {}}
        os.makedirs(self.p("artifacts", run_id, "win-signed"))
        j = self.job("build.yml", "manifest", run_id,
                     self.ctx({"tag": "v0.0.1"}, needs=needs, vars_={"PV_STUB_PAYLOAD": "0"}))
        self.assertEqual(j.result, "failure")
        self.assertIn("an unsigned APK outside a stub round", j.log)
        # the app key's secrets missing: the job fails, nothing signed reaches release.json
        run_id, jobs = self.build("v0.0.1", vars_=on, env=self.fake_sdk_env())
        self.assertEqual(jobs["sign-apk"].result, "failure")
        self.assertIn("the app key's secrets are not set in environment sign-apk", jobs["sign-apk"].log)
        self.assertEqual(jobs["manifest"].result, "skipped")

    def test_a_re_run_of_some_jobs_signs_nothing_on_the_old_tag_check(self):
        """Review 7 M1 (owner: "fix now"): GitHub keeps the result and outputs of the jobs a
        re-run leaves out ("Re-run failed jobs", "gh run rerun --job"), so verify-tag's success
        from attempt 1 would stand for a tag published or retired since. Every job after the
        gate runs only when the gate ran in its own attempt. "Re-run all jobs" re-runs the gate
        and still signs a young, unpublished tag (not pinned to attempt 1)."""
        on = dict(AZURE, PV_SIGN_APK="1")
        after_gate = ("stub-payload", "sign-windows", "sign-apk", "manifest")
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run1, jobs1 = self.build("v0.0.1")
        self.assertEqual(jobs1["verify-tag"].outputs.get("attempt"), "1")
        self.assertEqual(jobs1["manifest"].result, "success", jobs1["manifest"])
        self.published(self.publish(run1, self.sign(run1)[1]))
        # v0.0.1 is published; the bot re-runs parts of its build with the signing jobs switched on
        for attempt, start, again in (("2", {"stub-payload"}, after_gate),
                                      ("3", {"sign-windows"}, ("sign-windows", "manifest")),
                                      ("4", {"sign-apk"}, ("sign-apk", "manifest"))):
            with self.subTest(start=start):
                jobs = self.rerun(run1, jobs1, "v0.0.1", attempt, start, vars_=on,
                                  env=self.fake_sdk_env(), secrets=self.APK_SECRETS)
                self.assertIs(jobs["verify-tag"], jobs1["verify-tag"])   # not re-run: attempt 1's verdict
                for j in again:
                    self.assertEqual(jobs[j].result, "skipped", (j, jobs[j]))
        # "Re-run all jobs": the gate runs again and refuses the published version
        jobs = self.rerun(run1, jobs1, "v0.0.1", "5", vars_=on, env=self.fake_sdk_env(), secrets=self.APK_SECRETS)
        self.assertEqual(jobs["verify-tag"].result, "failure")
        self.assertIn("0.0.1 is not above 0.0.1, published on public", jobs["verify-tag"].log)
        for j in after_gate:
            self.assertEqual(jobs[j].result, "skipped", j)
        # a young, unpublished tag: Azure is not here, so sign-windows fails after it started
        self.snapshot("0.0.2")
        self.assertEqual(self.cut("0.0.2").returncode, 0)
        run2, jobs2 = self.build("v0.0.2", vars_=on, env=self.fake_sdk_env(), secrets=self.APK_SECRETS)
        self.assertEqual(jobs2["sign-apk"].result, "success", jobs2["sign-apk"])
        self.assertEqual(jobs2["sign-windows"].result, "failure")
        # "Re-run failed jobs": sign-windows (and manifest after it) again, the gate not: skipped
        jobs = self.rerun(run2, jobs2, "v0.0.2", "2", {"sign-windows"}, vars_=on,
                          env=self.fake_sdk_env(), secrets=self.APK_SECRETS)
        self.assertEqual(jobs["sign-windows"].result, "skipped")
        self.assertEqual(jobs["manifest"].result, "skipped")
        # "Re-run all jobs": both signing jobs start again in attempt 3. The fake artifact store
        # keeps one attempt; attempt 1's is moved aside
        os.rename(self.p("artifacts", run2), self.p("artifacts", f"{run2}-attempt1"))
        jobs = self.rerun(run2, jobs2, "v0.0.2", "3", vars_=on, env=self.fake_sdk_env(), secrets=self.APK_SECRETS)
        self.assertEqual(jobs["verify-tag"].outputs.get("attempt"), "3")
        self.assertEqual(jobs["sign-apk"].result, "success", jobs["sign-apk"])
        self.assertEqual(jobs["sign-windows"].result, "failure")   # it started: the jsign step ran
        self.assertIn("--- jsign, pinned by hash", jobs["sign-windows"].log)

    def test_apk_signing_with_the_real_sdk(self):
        """The stub's APK and the signing commands with the Android SDK's own aapt2, zipalign and
        apksigner and a throwaway keystore (as REHEARSAL.md S16 makes): where this PC has them."""
        sdk = os.environ.get("ANDROID_HOME") or os.path.expanduser("~/Android/Sdk")
        if not (os.path.isdir(os.path.join(sdk, "build-tools")) and shutil.which("keytool")):
            self.skipTest("no Android SDK or keytool on this machine")
        ks = self.p("app.p12")
        self.run_ok("keytool", "-genkeypair", "-keystore", ks, "-storetype", "PKCS12", "-storepass",
                    "rehearsal-only", "-alias", "app", "-keyalg", "EC", "-groupname", "secp256r1",
                    "-dname", "CN=rehearsal-only", "-validity", "30")
        with open(ks, "rb") as f:
            import base64
            secrets = {"APK_APP_KEYSTORE": base64.b64encode(f.read()).decode(), "APK_APP_PASSWORD": "rehearsal-only"}
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run_id, jobs = self.build("v0.0.1", vars_={"PV_SIGN_APK": "1"}, env=dict(self.env, ANDROID_HOME=sdk),
                                  secrets=secrets, real_apk=True)
        self.assertIn("built a real APK: out/apk/pyrovision-tv-0.0.1.apk", jobs["stub-payload"].log)
        self.assertEqual(jobs["sign-apk"].result, "success", jobs["sign-apk"])
        self.assertRegex(jobs["sign-apk"].log, r"signed pyrovision-tv-0\.0\.1\.apk with the app key \(certificate SHA-256 [0-9a-f]{64}\)")
        self.assertEqual(jobs["manifest"].result, "success", jobs["manifest"])
        self.assertEqual(sorted(os.listdir(self.p("artifacts", run_id, "apk-signed"))), ["pyrovision-tv-0.0.1.apk"])

    def test_android_key_secrets_probe(self):
        """REHEARSAL.md test 25 step 4: the probe step prints set or not set, never a value."""
        for wf, job, var in (("build.yml", "sign-apk-probe", "PV_PROBE_SIGN_APK_ENV"),
                             ("publish.yml", "publish-env-probe", "PV_PROBE_PUBLISH_ENV")):
            with self.subTest(job=job):
                cond = wfrun.workflow(wf)["jobs"][job]["if"]
                self.assertFalse(wfrun.condition(cond, self.ctx({})))
                self.assertTrue(wfrun.condition(cond, self.ctx({}, vars_={var: "1"})))
                self.runs += 1
                j = self.job(wf, job, str(self.runs), self.ctx({}, vars_={var: "1"}, secrets=self.APK_SECRETS))
                self.assertIn("APK_APP_KEYSTORE: set", j.log)
                self.runs += 1
                j = self.job(wf, job, str(self.runs), self.ctx({}, vars_={var: "1"}))
                self.assertIn("APK_UPLOAD_PASSWORD: not set", j.log)
                for secret in self.APK_SECRETS.values():
                    self.assertNotIn(secret, j.log + j.summary)

    def test_manifest_runs_only_after_signing_or_its_skip(self):
        """The manifest job's if: (evaluated from the file) and its unsigned-files rule."""
        cond = wfrun.workflow("build.yml")["jobs"]["manifest"]["if"]
        for result, runs in (("success", True), ("skipped", True), ("failure", False), ("cancelled", False)):
            for signer in ("sign-windows", "sign-apk"):
                needs = {"verify-tag": {"result": "success", "outputs": {"attempt": "1"}}, "stub-payload": {"result": "success"},
                         "sign-windows": {"result": "success"}, "sign-apk": {"result": "skipped"}}
                needs[signer] = {"result": result}
                self.assertEqual(wfrun.condition(cond, self.ctx({}, needs=needs)), runs, (signer, result))
        sign_if = wfrun.workflow("build.yml")["jobs"]["sign-windows"]["if"]
        azure = {k: "x" for k in ("AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_SIGNING_ENDPOINT",
                                  "AZURE_SIGNING_ACCOUNT", "AZURE_SIGNING_PROFILE")}
        ok = {"verify-tag": {"result": "success", "outputs": {"attempt": "1"}}, "stub-payload": {"result": "success"}}
        self.assertTrue(wfrun.condition(sign_if, self.ctx({}, needs=ok, vars_=azure)))
        self.assertFalse(wfrun.condition(sign_if, self.ctx({}, needs=ok, vars_=azure, attempt="2")))
        self.assertFalse(wfrun.condition(sign_if, self.ctx({}, needs=dict(ok, **{"verify-tag": {"result": "failure"}}),
                                                            vars_=azure)))
        self.assertFalse(wfrun.condition(sign_if, self.ctx({}, needs=ok, vars_=dict(azure, AZURE_SIGNING_PROFILE=""))))
        self.assertFalse(wfrun.condition(sign_if, self.ctx({}, needs=ok, vars_=azure, ref="refs/heads/x")))
        # unsigned Windows files outside a stub round stop the job "release.json"
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run_id, jobs = self.build("v0.0.1", upto="sign-apk-probe")
        needs = {k: {"result": j.result, "outputs": j.outputs} for k, j in jobs.items()}
        j = self.job("build.yml", "manifest", run_id,
                     self.ctx({"tag": "v0.0.1"}, needs=needs, vars_={"PV_STUB_PAYLOAD": "0"}))
        self.assertEqual(j.result, "failure")
        self.assertIn("unsigned Windows files outside a stub round", j.log)

    def test_publish_check_refusals(self):
        self.snapshot("0.0.1")
        self.assertEqual(self.cut("0.0.1").returncode, 0)
        run = self.built("v0.0.1")
        _, b64, _ = self.sign(run)
        jobs = self.publish(run, b64, ref="refs/heads/rh-other")
        self.assertIn("start publish.yml on main, not refs/heads/rh-other", jobs["check"].log)
        jobs = self.publish(run, "not base64!")
        self.assertIn("sig_b64 is not one base64 line of at most 16 KiB", jobs["check"].log)
        jobs = self.publish("1x", b64)
        self.assertIn("run_id is not a run number", jobs["check"].log)
        # a run that is not a green build.yml run on main
        rec = json.load(open(self.p("gh", "runs", f"{run}.json")))
        for k, v in (("path", ".github/workflows/publish.yml"), ("head_branch", "rh-other"),
                     ("conclusion", "failure")):
            with open(self.p("gh", "runs", "99.json"), "w") as f:
                json.dump(dict(rec, **{k: v}), f)
            jobs = self.publish("99", b64)
            self.assertIn("run 99 is not a successful build.yml run on main of this repo", jobs["check"].log, k)
        # the run's path as GitHub may write it (REHEARSAL.md test 11 step 7)
        with open(self.p("gh", "runs", f"{run}.json"), "w") as f:
            json.dump(dict(rec, path=".github/workflows/build.yml@refs/heads/main"), f)
        # a signature over another release.json (REHEARSAL.md test 15)
        self.snapshot("0.0.2")
        self.assertEqual(self.cut("0.0.2").returncode, 0)
        run2 = self.built("v0.0.2")
        jobs = self.publish(run2, b64)
        self.assertEqual(jobs["check"].result, "failure")
        self.assertIn("Signature verification failed", jobs["check"].log)
        self.assertNotIn("publish", jobs)
        # branch updates with more than update files
        seed = self.p("seed")
        with open(os.path.join(seed, "probe.txt"), "w") as f:
            f.write("probe\n")
        self.git(seed, "add", "probe.txt")
        self.git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "probe")
        self.git(seed, "push", "-q", self.updates, "updates")
        jobs = self.publish(run, b64)
        self.assertIn("branch updates holds more than v2/ and README: probe.txt", jobs["check"].log)
        d = self.daily()
        self.assertEqual(d.result, "failure")
        self.assertIn("branch updates holds more than v2/ and README: probe.txt", d.log)

    def test_oidc_subject_checks(self):
        """build.yml's claims job (its second step; the first needs GitHub's token) and daily.yml."""
        wf = wfrun.workflow("build.yml")
        step = next(st for st in wf["jobs"]["oidc-claims"]["steps"]
                    if st.get("name") == "is this subject fit to copy into Azure?")
        for sub, default, fit in (("repo:STAGING/rh-releases:environment:sign", "true", True),
                                  ("repo:STAGING/rh-releases:environment:sign", "false", False),
                                  ("repo:STAGING/rh-releases:ref:refs/heads/main", "true", False),
                                  ("repo:STAGING/rh-releases:job_workflow_ref:STAGING/rh-releases/"
                                   ".github/workflows/build.yml@refs/heads/main", "true", False)):
            with open(self.p("gh", "oidc_use_default"), "w") as f:
                f.write(default)
            ws = self.p(f"oidc-{len(self.captured)}")
            os.makedirs(ws)
            with open(os.path.join(ws, "claims.json"), "w") as f:
                json.dump({"sub": sub}, f)
            r = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=ws, capture_output=True, text=True,
                               env=dict(self.env, GH_TOKEN="fake", GITHUB_REPOSITORY=REL_REPO,
                                        GITHUB_STEP_SUMMARY=os.path.join(ws, "summary")))
            self.captured.append(r.stdout + r.stderr)
            self.assertEqual(r.returncode == 0, fit, (sub, default, r.stdout))
            self.assertIn("FIT TO COPY" if fit else "DO NOT COPY", r.stdout)
        self.assertEqual(self.daily("true").result, "success")
        d = self.daily("false")
        self.assertEqual(d.result, "failure")
        self.assertIn("the OIDC subject template was changed (use_default false)", d.log)

    def test_probe_jobs_are_off_unless_switched_on(self):
        p = wfrun.workflow("publish.yml")["jobs"]["publish-env-probe"]["if"]
        b = wfrun.workflow("build.yml")["jobs"]["oidc-claims"]["if"]
        self.assertFalse(wfrun.condition(p, self.ctx({})))
        self.assertTrue(wfrun.condition(p, self.ctx({}, vars_={"PV_PROBE_PUBLISH_ENV": "1"})))
        self.assertFalse(wfrun.condition(b, self.ctx({})))
        self.assertTrue(wfrun.condition(b, self.ctx({}, vars_={"PV_SHOW_OIDC_CLAIMS": "1"})))

    # ------------------------------------------------------------ REHEARSAL.md's quotes

    def test_rehearsal_quotes(self):
        """Every message REHEARSAL.md quotes in an "Expected" paragraph is one the code prints
        (review 2, M-b): in `code` form (with <...> for a value) it must appear in what this
        scenario printed, or, for a message only GitHub can bring out, in a workflow's run:
        block; a "quoted" text is GitHub's, Azure's or ssh's own words and must be in the list
        below or in what this scenario printed. A message that is changed or removed in the code
        makes this test fail until REHEARSAL.md is changed with it."""
        # the rehearsal in short, with every failure it quotes; REHEARSAL.md's test in a comment
        self.snapshot("0.0.1", engine_release=12)
        nokey = self.p("nokey")                                                 # 3: no touch
        shutil.copyfile(self.key + ".pub", nokey + ".pub")
        self.cut("0.0.1", extra={"PV_SIGNING_KEY": nokey})
        self.assertEqual(self.cut("0.0.1").returncode, 0)                       # 3, 1
        run1 = self.built("v0.0.1")                                             # R2
        self.sign_without_terminal([self.SIGN, self.release_of(run1)])          # R4: no terminal
        with open(self.p("bad-key"), "w") as f:                                 # if a test goes wrong
            f.write("not a key\n")
        os.chmod(self.p("bad-key"), 0o600)
        _, rel1 = self.try_sign(run1, env=dict(self.sign_env(), PV_SIGNING_KEY=self.p("bad-key")))
        self.run_ok("ssh-keygen", "-q", "-t", "ed25519", "-N", "a passphrase", "-C", "x", "-f", self.p("locked"))
        self.sign_sh(rel1, env=dict(self.sign_env(), PV_SIGNING_KEY=self.p("locked")),
                     interrupt_at="passphrase")                                 # Ctrl-C at the PIN
        _, b64_1, _ = self.sign(run1)                                           # R4
        self.published(self.publish(run1, b64_1))                               # R5, 7, 2, 4, 24
        self.published(self.publish(run1, b64_1))                               # 11 step 4, 22
        self.build("v0.0.1")                                                    # 22 step 2
        time.sleep(1.1)
        self.cut("0.0.1")                                     # if a test goes wrong: the push
        self.build("v0.0.1", ref="refs/heads/rh-other")                         # 10
        self.publish(run1, b64_1, ref="refs/heads/rh-other")                    # 10b
        self.snapshot("0.0.2", engine_release=12)
        self.assertEqual(self.cut("0.0.2").returncode, 0)                       # 12
        run_a = self.built("v0.0.2")
        self.publish(run_a, b64_1)                                              # 15
        self.git(self.pub, "tag", "-a", "-m", "probe", "v0.0.4")                # 14
        self.git(self.pub, "push", "-q", self.remote, "v0.0.4")
        self.build("v0.0.4")
        self.build("v0.0.1", vars_=dict(AZURE, PV_SIGN_APK="1"))               # 14b
        self.build("v0.0.2", vars_={"PV_SIGN_APK": "1"}, env=self.fake_sdk_env(),  # 25
                   secrets=self.APK_SECRETS)
        self.runs += 1
        self.job("publish.yml", "publish-env-probe", str(self.runs),
                 self.ctx({}, vars_={"PV_PROBE_PUBLISH_ENV": "1"}))
        run_b = self.built("v0.0.2")                                            # step B
        run_c = self.built("v0.0.2")                                            # 18
        _, b64_b, rel_b = self.sign(run_b)
        self.assertNotEqual(self.try_sign(run_c)[0].returncode, 0)              # 18 step 2
        run_c = self.built("v0.0.2", seq_after="2")                             # 18 step 3: D
        _, b64_c, _ = self.sign(run_c)
        # if a test goes wrong, a half publish: past 72 hours, and a new build of a used-up version
        written = calendar.timegm(time.strptime(json.load(open(rel_b))["date"], "%Y-%m-%dT%H:%M:%SZ"))
        self.check_next(rel_b, self.files_of(run_b), now=written + 73 * 3600)
        self.published(self.publish(run_c, b64_c))
        self.sh("bash", os.path.join(TOOLS, "r2-upload.sh"), "files", rel_b, rel_b + ".sig", self.files_of(run_b))
        self.assertEqual(self.daily().result, "success")
        os.unlink(self.p("r2", "bucket", "updates", "v2", "public.json.sig"))
        self.assertIn("public: R2 is behind branch updates", self.daily().log)
        self.assertEqual(self.finish_r2("public")["finish-r2"].result, "success")  # 18 step 8
        self.assertEqual(self.daily().result, "success")
        self.publish(run_b, b64_b)                                              # 19
        self.build("v0.0.2", vars_={"RELEASE_NAMESPACE": "pyrovision-release"})
        self.cut("0.0.3-e12")                                                   # 20, no snapshot
        self.snapshot("0.0.3", engine_release=12)
        flag = self.p("second-call")
        self.cut("0.0.3-e12", extra={"PV_CHECK_HISTORY": f"[ ! -e {flag} ] && touch {flag}"})
        self.assertEqual(self.cut("0.0.3-e12").returncode, 0)
        run_d = self.built("drop-0.0.3-e12")
        _, b64_d, _ = self.sign(run_d)
        self.publish(run_d, b64_d, env=dict(self.env, FAKE_R2_GET_DENIED="1"))  # 18, if it fails
        jobs = self.publish(run_d, b64_d, env=dict(self.env, FAKE_GH_NOT_IMMUTABLE="1"))  # 24
        self.assertEqual(jobs["publish"].result, "failure")
        self.published(self.publish(run_d, b64_d))
        self.check_quotes("\n".join(self.captured))

    # GitHub's, Cloudflare's and ssh's own words, and GitHub's setting names: they cannot be
    # checked on this machine (the rehearsal checks them)
    GITHUB_WORDS = {
        "Hi STAGING/rh-source! You've successfully authenticated", "No ref found",
        "Permission to STAGING/rh-releases.git denied",
        "Resource not accessible by personal access token", "AccessDenied",
        "Restrict updates", "restrict creations", "GitHub Actions", "Re-run all jobs", "Deployments",
        "Waiting for review",
    }

    def check_quotes(self, seen):
        if os.environ.get("PV_QUOTES_DUMP"):  # what the scenario printed, to write REHEARSAL.md from
            with open(os.environ["PV_QUOTES_DUMP"], "w") as f:
                f.write(seen)
        with open(os.path.join(REPO, "REHEARSAL.md")) as f:
            doc = f.read()
        run_text = ""
        for name in ("build.yml", "publish.yml", "daily.yml"):
            wf = wfrun.workflow(name)
            for job in wf["jobs"].values():
                for step in job.get("steps", []):
                    run_text += step.get("run", "") + "\n"
        run_skel = re.sub(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\$\([^)]*\)", "\x00", run_text)
        # job and step names: GitHub shows them, the workflows set them
        names = set()
        for name in ("build.yml", "publish.yml", "daily.yml"):
            for job in wfrun.workflow(name)["jobs"].values():
                names.add(job.get("name", ""))
                names.update(step.get("name", "") for step in job.get("steps", []))
        end = r"(?=\n\s*\n|^Send back:|^## |^### |\Z)"
        paragraphs = re.findall(r"^Expected[^\n:]*:(.*?)" + end, doc, re.M | re.S)
        self.assertGreater(len(paragraphs), 20)
        # and, for the `code` form only: the "If it fails" paragraphs, the stub run's steps and
        # the section "If a test goes wrong"
        more = re.findall(r"^If it fails[^\n:]*:(.*?)" + end, doc, re.M | re.S)
        more += re.findall(r"^(R[1-5]\..*?)" + end, doc, re.M | re.S)
        more += re.findall(r"^## If a test goes wrong\n(.*?)(?=^## )", doc, re.M | re.S)
        # and the numbered steps: a step that says when to act quotes the code's words too
        # (review 3, L5: "touch the key again: pushing" in test 3 step 4 and test 1 step 5)
        steps = re.findall(r"^(?:[SV]?\d+[a-z]?)\. (.*?)(?=^(?:[SV]?\d+[a-z]?)\. |\n\s*\n|\Z)", doc, re.M | re.S)
        self.assertGreater(len(more), 20)
        command = re.compile(r"(?:git|gh|BOT|secret-tool|ssh|cat|rm|cd|if:|id-token:|environment:|\.\.\.)(?=[\s=]|$)"
                             r"|GIT_|GH_|PV_|local/")
        checked, missing = 0, []
        for para in paragraphs + more + steps:
            expected = para in paragraphs
            in_step = para in steps and para not in more and not expected
            para = " ".join(para.split())
            for q in re.findall(r"`([^`]+)`", para):
                if " " not in q or command.match(q):
                    continue  # a name, a value or a command, not a message
                if in_step and not re.match(r"[a-z][a-z ]+: ", q):
                    continue  # in a step, only a message (words, a colon) is the code's
                checked += 1
                pattern = ".+?".join(re.escape(x) for x in re.split(r"<[^>]+>", q))
                skel = re.sub(r"<[^>]+>", "\x00", q)
                if not re.search(pattern, seen) and skel not in run_skel:
                    missing.append(q)
            for q in re.findall(r'"([^"]+)"', para) if expected else ():
                checked += 1
                pattern = ".+?".join(re.escape(x) for x in re.split(r"<[^>]+>", q))
                named = any(n.startswith(q) for n in names if n)  # "the job "X"": shown as X (...)
                if q not in self.GITHUB_WORDS and not named and not re.search(pattern, seen):
                    missing.append(f'"{q}"')
        self.assertGreater(checked, 25)
        self.maxDiff = None
        self.assertEqual(missing, [], "REHEARSAL.md quotes text the code does not print")
        self.assertGreater(len(names), 20)


if __name__ == "__main__":
    unittest.main()
