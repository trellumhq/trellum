"""Read-only evidence of a downstream close on the original Nginx SSE request."""
import asyncio
import json
import math
import re
import subprocess

CLIENT_CLOSE = re.compile(
    r'^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2} \[info\] (\d+)#\d+: \*(\d+) (?:epoll_wait\(\) reported that |kevent\(\) reported that )?'
    r'client prematurely closed connection, '
    r'so upstream connection is closed too\b.*?request: "POST ([^ "]+) HTTP/1\.1"'
)


def interruption(log, headers, started, ended, finished):
    path = headers["path"]
    closed = set()
    for line in log.splitlines():
        # Match Nginx's diagnostic to the immediately following request on that worker/connection.
        if match := CLIENT_CLOSE.match(line):
            pid, connection, request_path = match.groups()
            if request_path == path:
                closed.add((int(pid), int(connection)))
            continue
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
            end, duration = row["end"], row["duration"]
            connection = (row["pid"], row["connection"])
            if any(type(number) is not int or number < 1 for number in connection):
                continue
            client_closed = connection in closed
            closed.discard(connection)
            if (client_closed and row["request_id"] == headers["request_id"] and row["uri"] == path
                    and row["method"] == "POST" and row["status"] == 200 and row["completion"] == ""
                    and type(end) in (int, float) and type(duration) in (int, float)
                    and math.isfinite(end) and math.isfinite(duration) and duration > 0
                    and end - duration <= headers["time"] + 0.002
                    and headers["time"] <= started <= end <= ended and end < finished):
                return {**{key: row[key] for key in ("request_id", "uri", "method", "status",
                                                     "completion", "end", "duration", "pid", "connection")},
                        "client_closed": True, "headers_received": headers["time"],
                        "action_started": started, "action_ended": ended}
        except (ValueError, KeyError, TypeError):
            continue
    return None


async def read_proxy_log(command):
    try:
        result = await asyncio.to_thread(
            subprocess.run, command, capture_output=True, text=True, timeout=3, check=True,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    return result.stdout
