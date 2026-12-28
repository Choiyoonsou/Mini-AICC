"""규칙 검증: 저장소 사본의 코드를 바꿔 판정이 실제로 뒤집히는지 확인

  python3 -m unittest secaudit.test_secaudit

항상 '취약'이나 항상 '양호'만 내는 규칙은 여기서 걸린다. 원본 파일은 건드리지 않는다.
"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from . import core, live_checks, report, static_checks  # noqa: F401

REPO = Path(__file__).resolve().parent.parent
SEC = static_checks.JAVA + "config/SecurityConfig.java"
CTRL, CRYPTO, PAGE = static_checks.CONTROLLER, static_checks.CRYPTO, static_checks.CRM_PAGE
DC = "docker-compose.yml"
V, O = core.VULN, core.OK

# 규칙: (바꾼 뒤 기대 판정, [(파일, 기존, 변경)])   기존이 None 이면 파일 끝에 추가
CASES = {
    "SBC-01": (V, [("sbc/kamailio.cfg", "if ($Ri == EXT_IP && !pike_check_req())", "# if (!pike_check_req())\n\tif (0)")]),
    "SBC-02": (V, [("sbc/kamailio.cfg", " || !($si =~ CARRIER_NET)", "")]),
    "SBC-03": (O, [("sbc/kamailio.cfg", "\t\t\tws_handle_handshake();", '\t\t\tif (!($hdr(Origin) =~ "^http://localhost")) exit;\n\t\t\tws_handle_handshake();')]),
    "SBC-04": (O, [("sbc/kamailio.cfg", 'listen=tcp:EXT_IP:8088 name "ws"', 'listen=tls:EXT_IP:8089 name "wss"')]),
    "PBX-01": (O, [("pbx/ari.conf", "read_only=no", "read_only=no\npassword_format=crypt")]),
    "PBX-02": (O, [("pbx/extensions.conf", "Set(__CALLER=${CALLERID(num)})", "Set(__CALLER=${FILTER(0-9+,${CALLERID(num)})})")]),
    "PBX-03": (V, [("pbx/pjsip-pbx2.conf", None, "\n[anonymous]\ntype=endpoint\n")]),
    "STT-01": (O, [("stt/app/main.py", "app = web.Application()", "app = web.Application(middlewares=[auth])")]),
    "STT-02": (V, [(DC, "${STORE_RAW_TEXT:-0}", "${STORE_RAW_TEXT:-1}")]),
    "BOT-01": (V, [("voicebot/orchestrator.py", "check_answer(raw, doc, question)", "None")]),
    "BOT-02": (O, [("voicebot/main.py", "app = web.Application()", "app = web.Application(middlewares=[auth])")]),
    "BOT-03": (O, [("voicebot/static/index.html", "발신 ${m.caller}`", "발신 ${esc(m.caller)}`")]),
    "CRM-01": (V, [(SEC, "anyRequest().denyAll()", "anyRequest().permitAll()")]),
    "CRM-02": (V, [(CTRL, "playRecording(@PathVariable String callId, Principal who)", "playRecording(@PathVariable String callId, @RequestParam String actor)")]),
    "CRM-03": (V, [(CRYPTO, "Path path = safePath(rawPath);", "Path path = Path.of(rawPath);"),
                   (CTRL, "crypto.safePath(recording).toString()", "recording")]),
    "CRM-04": (O, [(PAGE, "onclick=\"selectCall('${c.CALL_ID}')\"", 'data-id="${esc(c.CALL_ID)}"')] + [(PAGE, "${%s.%s%s}" % (v, f, d), "${esc(%s.%s)}" % (v, f))
                   for v in "cr" for f in ("CALL_ID", "CALLER", "PBX_NODE", "PHONE", "ACTOR", "TARGET_ID", "DETAIL")
                   for d in ("", "||'-'", " || '-'", " || phone")]),
    "CRM-05": (V, [(CTRL, 'caller.replaceAll("[^0-9]", "")', "caller")]),
    "CRM-06": (V, [(CRYPTO, 'Cipher.getInstance("AES/GCM/NoPadding")', 'Cipher.getInstance("AES/ECB/PKCS5Padding")')]),
    "CRM-07": (V, [(CTRL, "fails != null && fails >= 3", "false")]),
    "LEG-01": (O, [("legacy-billing/legacy_billing.c", "static void reply_busy", "static int verify_hmac(void);\nstatic void reply_busy")]),
    "LEG-02": (V, [("legacy-billing/legacy_billing.c", 'strcpy(res_code, "4004")', "strcpy(res_code, phone)")]),
    "OPS-01": (O, [("console/app.py", "app = web.Application()", "app = web.Application(middlewares=[auth])")]),
    "OPS-02": (O, [(DC, "- /var/run/docker.sock:/var/run/docker.sock", "- /tmp/x:/tmp/x")]),
    "OPS-03": (O, [(DC, "privileged: true", "privileged: false")]),
    "OPS-04": (O, [(DC, "GF_SECURITY_ADMIN_PASSWORD: admin", "GF_SECURITY_ADMIN_PASSWORD: ${GRAFANA_PASSWORD:?}")]),
    "OPS-05": (V, [(DC, '"127.0.0.1:8090:8090"', '"8090:8090"')]),
    "OPS-06": (O, [(f + "/Dockerfile", None, "\nUSER app\n") for f in ("crm-api", "stt", "tts", "legacy-billing")]),
    "OPS-07": (V, [("k8s/configmap.yaml", None, "\nAICC_DB_PASSWORD=" + "Dummy" * 3 + "\n")]),
    "DEP-01": (O, [("k8s/crm-api.yaml", "          imagePullPolicy", "          securityContext: { runAsNonRoot: true, allowPrivilegeEscalation: false }\n          imagePullPolicy")]),
    "DEP-02": (O, [("tts/Dockerfile", None, "\nRUN sha256sum -c sums\n"), (".github/workflows/ci.yml", None, "\n# x\n      - run: sha256sum -c sums\n")]),
    "DEP-03": (O, [(".github/workflows/ci.yml", "@v4", "@" + "a" * 40)]),
}


class RuleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="secaudit-"))
        files = subprocess.check_output(["git", "-C", str(REPO), "ls-files", "-z", "--cached", "--others", "--exclude-standard"]).decode().split("\0")
        for f in files:
            if f and (REPO / f).is_file() and not f.endswith((".wav", ".png")):
                (cls.tmp / f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(REPO / f, cls.tmp / f)
        subprocess.check_call(["git", "-C", str(cls.tmp), "init", "-q"])
        subprocess.check_call(["git", "-C", str(cls.tmp), "add", "-A"])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def status(self, rid):
        r = core.run(self.tmp, only=rid)[0]
        return r["status"], r["detail"]

    def test_every_static_rule_has_a_case(self):
        self.assertEqual({r["id"] for r in core.RULES if not r["live"]}, set(CASES))

    def test_each_rule_flips(self):
        for rid, (want, edits) in CASES.items():
            with self.subTest(rule=rid):
                before = {f: (self.tmp / f).read_text(encoding="utf-8") for f, _, _ in edits}
                start = self.status(rid)
                self.assertEqual(start[0], O if want == V else V, start[1])
                try:
                    changed = False
                    for f, old, new in edits:
                        text = (self.tmp / f).read_text(encoding="utf-8")
                        after = text + new if old is None else text.replace(old, new)
                        changed = changed or after != text
                        (self.tmp / f).write_text(after, encoding="utf-8")
                    self.assertTrue(changed, "변경할 코드를 찾지 못함")
                    got = self.status(rid)
                    self.assertEqual(got[0], want, got[1])
                finally:
                    for f, text in before.items():
                        (self.tmp / f).write_text(text, encoding="utf-8")

    def test_missing_source_is_not_reported_as_ok(self):
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual({r["status"] for r in core.run(empty)}, {core.UNKNOWN})

    def test_secret_value_never_printed(self):
        res = core.run(self.tmp)
        zs = core.zones(res)
        for line in (self.tmp / "pbx/ari.conf").read_text(encoding="utf-8").splitlines():
            if line.startswith("password="):
                self.assertNotIn(line.split("=", 1)[1], report.text(res, zs, True) + report.html(res, zs) + report.prom(res, zs))


if __name__ == "__main__":
    unittest.main()
