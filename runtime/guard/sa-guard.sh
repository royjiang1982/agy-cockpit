#!/bin/sh
# 子代理防派生与高危命令 PreToolUse 钩子。用法：sa-guard.sh <agy|codex|grok>
# 既无子代理标记也无可能活跃的 AGY Swarm 名单时免启 Python。

roster_is_finished() {
  # awk 可能截断含 NUL 的记录；替换为非法控制字节。保留的结束标记仅在完整读完后写入。
  { LC_ALL=C tr '\000\036' '\001\001' < "$1" && printf '\036\n'; } 2>/dev/null |
    LC_ALL=C awk '
    function valid_utf8(line) {
      if (line !~ /[\200-\377]/) return 1
      gsub(utf8, ".", line)
      return line !~ /[\200-\377]/
    }

    function skip_space() {
      while (substr(doc, pos, 1) ~ /^[ \t\r\n]$/) pos++
    }

    function take(ch) {
      skip_space()
      if (substr(doc, pos, 1) != ch) return 0
      pos++
      return 1
    }

    function need(ch) {
      if (!take(ch)) exit 1
    }

    function scan_string(decode,    raw, value, hex, code, i) {
      skip_space()
      if (!match(substr(doc, pos),
          /^"([^"\\\001-\037]|\\(["\\\/bfnrt]|u[[:xdigit:]][[:xdigit:]][[:xdigit:]][[:xdigit:]]))*"/)) exit 1
      if (decode) raw = substr(doc, pos + 1, RLENGTH - 2)
      pos += RLENGTH

      # Only escapes producing printable ASCII can match a policy key or role.
      while (match(raw, /\\/)) {
        value = value substr(raw, 1, RSTART - 1)
        raw = substr(raw, RSTART + 1)
        if (substr(raw, 1, 1) != "u") return ""
        hex = tolower(substr(raw, 2, 4))
        code = 0
        for (i = 1; i <= 4; i++) {
          code = code * 16 + index("0123456789abcdef", substr(hex, i, 1)) - 1
        }
        if (code < 32 || code > 126) return ""
        value = value sprintf("%c", code)
        raw = substr(raw, 6)
      }
      return value raw
    }

    # Validate a JSON value and return 1 only for the literal true.
    function scan_value(    start, is_true) {
      skip_space()
      start = substr(doc, pos, 1)
      if (start == "{") {
        scan_object("")
      } else if (start == "[") {
        pos++
        if (!take("]")) {
          do {
            scan_value()
          } while (take(","))
          need("]")
        }
      } else if (start == "\"") {
        scan_string(0)
      } else {
        if (!match(substr(doc, pos), /^(true|false|null|-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?)/)) exit 1
        is_true = substr(doc, pos, RLENGTH) == "true"
        pos += RLENGTH
        return is_true
      }
      return 0
    }

    function scan_object(scope,    key, seen_members, roles, coordinators, flags, killed) {
      need("{")
      if (!take("}")) {
        do {
          key = scan_string(scope == "document" || scope == "member")
          need(":")
          if (scope == "document" && key == "members") {
            if (seen_members++) exit 1
            scan_object("roster")
          } else if (scope == "roster") {
            scan_object("member")
          } else if (scope == "member" && key == "role") {
            roles++
            skip_space()
            if (substr(doc, pos, 1) == "\"") {
              if (tolower(scan_string(1)) == "coordinator") coordinators++
            } else {
              scan_value()
            }
          } else if (scope == "member" && key == "killed") {
            flags++
            killed += scan_value()
          } else {
            scan_value()
          }
        } while (take(","))
        need("}")
      }
      if (scope == "document" && !seen_members) exit 1
      if (scope == "member") {
        # Repeated fields must agree before they can establish either condition.
        if (roles && coordinators == roles) return
        if (!flags || killed != flags) exit 1
      }
    }

    BEGIN {
      tail = "[\200-\277]"
      utf8 = "[\302-\337]" tail \
        "|(\340[\240-\277]|[\341-\354\356-\357]" tail "|\355[\200-\237])" tail \
        "|(\360[\220-\277]|[\361-\363]" tail "|\364[\200-\217])" tail tail
      while ((rc = getline) > 0) {
        if (complete || !valid_utf8($0)) exit 1
        complete = sub(/\036$/, "")
        doc = doc $0 (complete ? "" : "\n")
      }
      if (rc < 0 || !complete) exit 1
      pos = 1
      scan_object("document")
      skip_space()
      exit (pos <= length(doc))
    }'
}

engine=$1
case "$engine" in
  agy|codex|grok) ;;
  *) exit 0 ;;
esac

in=$(cat)
if [ -n "${SA_GUARD_LOG:-}" ] && [ "${SA_GUARD_LOG}" != "/dev/null" ]; then
  printf '%s\n' "$in" >> "$SA_GUARD_LOG"
fi

if [ "${SA_SUBAGENT:-}" != "1" ]; then
  sess_dir=${ZOMI_SUBAGENT_SESSIONS_DIR:-/tmp/zomi-subagent-sessions}
  has_marker=0
  if [ -d "$sess_dir" ]; then
    for f in "$sess_dir"/*; do
      [ -e "$f" ] || break
      sid=${f##*/}
      case "$sid" in
        ''|*[!A-Za-z0-9._-]*) continue ;;
        *) has_marker=1; break ;;
      esac
    done
  fi
  has_roster=0
  if [ "$has_marker" -eq 0 ] && [ "$engine" = "agy" ]; then
    brain_dir=${ZOMI_SWARM_BRAIN_DIR:-$HOME/.gemini/antigravity/brain}
    for roster in "$brain_dir"/*/.system_generated/swarm/members.json \
                  "$brain_dir"/.[!.]*/.system_generated/swarm/members.json \
                  "$brain_dir"/..?*/.system_generated/swarm/members.json; do
      if [ -f "$roster" ] && ! roster_is_finished "$roster"; then
        has_roster=1
        break
      fi
    done
  fi
  if [ "$has_marker" -eq 0 ] && [ "$has_roster" -eq 0 ]; then
    [ "$engine" = "agy" ] && printf '{"decision":"ask"}\n'
    exit 0
  fi
fi

case "$0" in
  */*) dir=${0%/*} ;;
  *) dir=. ;;
esac
# Only explicit or potential subagents reach Python. The hint is not identity:
# it is used only when a payload can't be decoded to verify the session.
rc=0
out=$(printf '%s\n' "$in" | SA_GUARD_SUBAGENT_HINT=1 python3 "$dir/sa-guard-hook.py" "$engine") || rc=$?
case "$engine:$rc" in
  *:0|codex:2) ;;
  grok:2)
    case "$out" in
      '{"decision":"deny","reason":'*'}') ;;
      *) out='{"decision":"deny","reason":"sa-guard internal error"}' ;;
    esac
    ;;
  agy:*) rc=0; out='{"decision":"deny","reason":"sa-guard internal error"}' ;;
  grok:*) rc=2; out='{"decision":"deny","reason":"sa-guard internal error"}' ;;
  *) rc=2; out= ;;
esac
[ -z "$out" ] || printf '%s\n' "$out"
exit "$rc"
