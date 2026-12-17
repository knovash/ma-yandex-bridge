F=/data/opt/bin/commandslistener.sh
echo "=== $(hostname)"
mount -o remount,rw / 2>/dev/null
echo "match_count: $(grep -c '^    "избранное ".*hook_favorite "${PH#избранное }"' "$F")"
cp "$F" "$F.bak_fav1712" || exit 1
sed -i 's@^    "избранное ".*hook_favorite "${PH#избранное }".*return 0 ;;@    "избранное "*|"Избранное "*) cancel_say; case "$PH" in "Избранное "*) hook_favorite "${PH#Избранное }";; *) hook_favorite "${PH#избранное }";; esac; return 0 ;;@' "$F"
if sh -n "$F" 2>/dev/null; then echo SYNTAX_OK; else cp "$F.bak_fav1712" "$F"; echo ROLLBACK_SYNTAX; fi
grep -n 'case "$PH" in "Избранное "' "$F" && echo PATCH_APPLIED || echo PATCH_MISSING
mount -o remount,ro / 2>/dev/null
/etc/init.d/S97cmdlistener restart >/dev/null 2>&1; sleep 1
ps | grep 'commandslistene[r]' >/dev/null && echo LISTENER_RUNNING || echo LISTENER_NOT_RUNNING
echo PATCH_DONE