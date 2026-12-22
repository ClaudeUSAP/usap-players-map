#!/usr/bin/env bash
# .claude/hooks/on-stop.sh — garde déterministe AVANT la fin d'une session Claude Code.
# But : qu'un build cassé ou un indicateur malware ne puisse jamais être "fini"
#       (donc poussé → auto-déployé en prod) sans être vu.
# Contrat hook "Stop" : exit 2 + message sur stderr = Claude est renvoyé au travail ;
#                       exit 0 = la session peut s'arrêter.
# Contrat vérifié le 22/12/2026 (Claude Code 2.1.356, code.claude.com/docs/en/hooks) :
#   exit 2 → Claude ne s'arrête pas, stderr lui est renvoyé ; autre code ≠ 0 → erreur
#   non bloquante. Plafond intégré : 8 relances consécutives, puis la session s'arrête.
#   Timeout par défaut 600 s ; un hook qui dépasse ne bloque pas.

set -uo pipefail
cd "$(git rev-parse --show-toplevel 2>/dev/null || echo .)" || exit 0

# --- Ne garder que si la session a produit quelque chose à pousser ---
# (pas de surcoût sur une session de simple lecture)
# Commits pas encore poussés : vers l'upstream de la branche, ou à défaut vers la
# branche par défaut du remote (une branche neuve n'a pas encore d'upstream).
if git rev-parse --abbrev-ref '@{u}' >/dev/null 2>&1; then
  unpushed=$(git log '@{u}..' --oneline 2>/dev/null)
else
  unpushed=$(git log origin/HEAD.. --oneline 2>/dev/null)
fi
if git diff --quiet 2>/dev/null \
   && git diff --cached --quiet 2>/dev/null \
   && [ -z "$unpushed" ]; then
  exit 0
fi

fail=0
msg=""

# 1) Scan malware (obligatoire — incident 08/2026)
if [ -x scripts/malware-scan.sh ]; then
  if ! out=$(scripts/malware-scan.sh 2>&1); then
    msg+=$'\n❌ malware-scan a échoué :\n'"$out"$'\n'
    fail=1
  fi
else
  msg+=$'\n⚠️ scripts/malware-scan.sh introuvable ou non exécutable — garde incomplète.\n'
fi

# 2) Build (ne pas finir sur un build cassé qui partirait en prod)
if [ -f package.json ] && grep -q '"build"' package.json; then
  if ! out=$(npm run build 2>&1); then
    msg+=$'\n❌ npm run build a échoué :\n'"$(printf '%s\n' "$out" | tail -40)"$'\n'
    fail=1
  fi
fi

if [ "$fail" = "1" ]; then
  printf '%b' "Checks non passés — à corriger avant de finir :$msg" >&2
  exit 2
fi

exit 0
