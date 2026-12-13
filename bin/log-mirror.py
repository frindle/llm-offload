#!/usr/bin/env python3
"""log-mirror: copy the queue's error/warning log lines to stdout so the container's log driver (Loki) gets them.

  log-mirror.py FILE...     tail -F the files; print only error/warn lines, scrubbed by error_digest's own rules
                            (signature() + mail_sample(): ids, numbers, URLs, quoted names and paths taken out).
Never a raw tail: the logs name files and jobs. The files stay as they are for the dashboard readers."""
import os, subprocess, sys
sys.path.append(os.path.dirname(os.path.realpath(__file__)))
import error_digest as ED


def scrub(line):
    """The line as it may leave the state volume, or None when it is not an error/warning."""
    if not ED.level(line):
        return None
    return ED.mail_sample(ED.signature(line)) or None


def main(files):
    p = subprocess.Popen(["tail", "-n0", "-q", "-F", *files], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    for line in p.stdout:
        out = scrub(line)
        if out:
            print(out, flush=True)
    return p.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
