"""install.sh reads riparr.conf without running it.

It used to source the file, so a Wi-Fi name with a space in it ran the second word as a
command and `set -e` ended the install (#13). Loads the real install.sh as a library and calls the
function its main() uses.
"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALL = os.path.join(HERE, "install.sh")
fails = 0
with tempfile.TemporaryDirectory() as d:
    pwned = os.path.join(d, "pwned")
    for conf, want in (
            ("RIPARR_PORT=9898\nRIPARR_WIFI_SSID=Toucan Sandwich\n", "9898"),
            ("RIPARR_WIFI_SSID=Bob's Wi-Fi\nRIPARR_WIFI_PSK=a$b`c\"d\n", "9797"),
            ("RIPARR_WIFI_PSK=$(touch %s)\nRIPARR_PORT=9001\r\n" % pwned, "9001"),
            ('RIPARR_PORT="9002"\n', "9002"),
            ("RIPARR_PORT=1;touch %s\n" % pwned, "9797"),
            ("RIPARR_PORT=0080\n", "80"),
            ("RIPARR_PORT=08\n", "8"),
            ("RIPARR_PORT=0\n", "9797"),
            ("RIPARR_PORT=70000\n", "9797"),
            ("RIPARR_PORT=99999999999999999999\n", "9797"),
            ("", "9797"), (None, "9797")):
        path = os.path.join(d, "riparr.conf")
        if conf is None:
            os.remove(path)
        else:
            with open(path, "w", newline="") as f:
                f.write(conf)
        r = subprocess.run(["bash", "-euo", "pipefail", "-c",
                            '. "$1"; PORT=$(conf_port "$2"); echo "$PORT"', "test", INSTALL, path],
                           env=dict(os.environ, RIPARR_INSTALL_LIB="1"),
                           capture_output=True, text=True)
        ok = r.returncode == 0 and r.stdout.strip() == want and not os.path.exists(pwned)
        fails += not ok
        print("  %s  %r -> %s" % ("PASS" if ok else "FAIL", conf, r.stdout.strip() or r.stderr))
sys.exit(1 if fails else 0)
