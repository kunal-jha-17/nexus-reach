#!/usr/bin/env bash
# Checks an Artemis API key against a LOCAL Nexus Reach (ARTEMIS_API_ENABLED=true).
# Use a throwaway data folder: this script creates test leads that a key is (rightly) not allowed to delete.
#
#   NR_KEY=nrk_... ./tools/artemis_key_check.sh            # default http://127.0.0.1:5055
#   NR_KEY=nrk_... NR_URL=http://127.0.0.1:5055 ./tools/artemis_key_check.sh
#
# Needs only curl and python3. Prints PASS/FAIL per check and exits 1 if anything failed.
set -u
URL="${NR_URL:-http://127.0.0.1:5055}"
KEY="${NR_KEY:?Set NR_KEY to the key the API keys card showed you}"
FAILS=0
TAG="keycheck-$(date +%s)"

call() {   # call METHOD PATH [JSON] -> prints "status<TAB>body"
  local m="$1" p="$2" d="${3:-}"
  if [ -n "$d" ]; then
    curl -s -o /tmp/nr_body.$$ -w '%{http_code}' -X "$m" "$URL$p" -H "Authorization: Bearer $KEY" \
         -H 'Content-Type: application/json' --data "$d"
  else
    curl -s -o /tmp/nr_body.$$ -w '%{http_code}' -X "$m" "$URL$p" -H "Authorization: Bearer $KEY"
  fi
}
field() { python3 -c "import json,sys; d=json.load(open('/tmp/nr_body.$$')); print(eval('d'+sys.argv[1]))" "$1" 2>/dev/null; }
expect() {  # expect LABEL STATUS CODE(or -) METHOD PATH [JSON]
  local label="$1" want="$2" code="$3"; shift 3
  local got; got=$(call "$@")
  local gotcode; gotcode=$(field '.get("code","-")')
  if [ "$got" = "$want" ] && { [ "$code" = "-" ] || [ "$gotcode" = "$code" ]; }; then
    echo "PASS  $label ($got${code:+ $gotcode})"
  else
    echo "FAIL  $label: wanted $want $code, got $got $gotcode -- $(head -c 200 /tmp/nr_body.$$)"; FAILS=$((FAILS+1))
  fi
}
new_lead() {   # new_lead NAME [CAMPAIGN] -> prints the id
  call POST /api/leads "{\"business_name\":\"$1 $TAG\",\"email\":\"$(echo "$1" | tr -dc 'a-z')$RANDOM@example.com\",\"campaign\":\"${2:-}\"}" >/dev/null
  field '["lead"]["id"]'
}

echo "== Reads and refusals"
expect "read: GET /api/stats"                      200 -  GET /api/stats
expect "read: GET /api/email-status"               200 -  GET /api/email-status
expect "refused: GET /api/settings"                403 not_allowed_for_key GET /api/settings
expect "refused: GET /api/connections"             403 not_allowed_for_key GET /api/connections
expect "refused: POST /api/keys"                   403 not_allowed_for_key POST /api/keys '{}'
expect "refused: DELETE /api/suppression"          403 not_allowed_for_key DELETE /api/suppression '{"value":"a@b.in"}'
KEY_SAVED="$KEY"; KEY="nrk_wrong"
expect "bad key: GET /api/stats"                   401 auth_failed GET /api/stats
KEY="$KEY_SAVED"

echo "== Setting up test leads (named '$TAG')"
FRESH=$(new_lead "Fresh")
DONE=$(new_lead "Contacted")
call POST "/api/leads/$DONE/mark-sent" '{"channel":"whatsapp"}' >/dev/null     # recorded as contacted (no email goes out)
echo "fresh lead $FRESH, contacted lead $DONE"

echo "== Guards"
expect "force on single send"                      400 force_not_allowed        POST "/api/leads/$DONE/send-email" '{"force":true}'
expect "daily plan above the daily limit"          400 limit_change_not_allowed POST /api/send-plan '{"count":100000,"mode":"daily","days":1}'
expect "change send_status"                        400 field_locked             PATCH "/api/leads/$DONE" '{"send_status":"unsent"}'
expect "mark replied (open -> closed is fine)"     200 -                        PATCH "/api/leads/$DONE" '{"stage":"replied"}'
expect "reopen a replied lead"                     400 field_locked             PATCH "/api/leads/$DONE" '{"stage":"contacted"}'
expect "bulk reopen incl. a replied lead"          400 field_locked             POST /api/leads/bulk "{\"ids\":[$FRESH,$DONE],\"action\":\"set_stage\",\"value\":\"new\"}"
expect "add do-not-contact (fine)"                 200 -                        PATCH "/api/leads/$FRESH" '{"do_not_contact":true}'
expect "clear do-not-contact"                      400 field_locked             PATCH "/api/leads/$FRESH" '{"do_not_contact":false}'
expect "bulk clear do-not-contact"                 400 field_locked             POST /api/leads/bulk "{\"ids\":[$FRESH],\"action\":\"set_dnc\",\"value\":false}"
expect "delete a contacted lead"                   400 delete_not_allowed       DELETE "/api/leads/$DONE"
expect "bulk delete incl. a contacted lead"        400 delete_not_allowed       POST /api/leads/bulk "{\"ids\":[$FRESH,$DONE],\"action\":\"delete\"}"
call POST /api/campaigns "{\"name\":\"Camp $TAG\"}" >/dev/null
CL=$(new_lead "Camp lead" "Camp $TAG"); call POST "/api/leads/$CL/mark-sent" '{"channel":"phone"}' >/dev/null
CAMP=$(python3 -c "import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1]))" "Camp $TAG")
expect "delete campaign with its contacted leads"  400 delete_not_allowed       DELETE "/api/campaigns/$CAMP?delete_leads=1"
expect "both leads still there"                    200 -                        GET "/api/leads/$DONE"
echo
echo "Leads named '$TAG' were left behind on purpose; delete them in the web app if you like."
rm -f /tmp/nr_body.$$
if [ "$FAILS" -eq 0 ]; then echo "ALL CHECKS PASSED"; else echo "$FAILS CHECK(S) FAILED"; exit 1; fi
