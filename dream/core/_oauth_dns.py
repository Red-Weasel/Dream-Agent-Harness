"""Isolated, read-only DNS helper. Input and output are bounded JSON on pipes.

Executed with Python -I and an empty environment. No URLs, configuration,
credentials, imports from the application, or caller-selected code are accepted.
The parent owns the process group and kills/reaps it on every exit path.
"""
import json
import socket
import sys

MAX_BYTES = 8192


def main():
    try:
        raw = sys.stdin.buffer.read(1025)
        if len(raw) > 1024:
            return 1
        value = json.loads(raw)
        if (not isinstance(value, dict) or set(value) != {'host', 'port'}
                or not isinstance(value['host'], str) or not 1 <= len(value['host']) <= 253
                or not value['host'].isascii() or type(value['port']) is not int
                or not 1 <= value['port'] <= 65535):
            return 1
        answers = socket.getaddrinfo(value['host'], value['port'], type=socket.SOCK_STREAM,
                                     proto=socket.IPPROTO_TCP)
        addresses = list(dict.fromkeys(row[4][0] for row in answers))
        if not addresses or len(addresses) > 32:
            return 1
        output = json.dumps(addresses, ensure_ascii=True).encode()
        if len(output) > MAX_BYTES:
            return 1
        sys.stdout.buffer.write(output)
        return 0
    except Exception:
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
