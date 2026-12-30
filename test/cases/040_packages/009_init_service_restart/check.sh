#!/bin/sh

LOG=/var/log/victim.out.log

# wait_for_starts N: wait until the service has logged N starts
wait_for_starts() {
	for i in $(seq 1 60); do
		[ "$(grep -c started $LOG)" = "$1" ] && return 0
		sleep 1
	done
	printf "service restart test suite FAILED: waiting for start %s\n" "$1" > /dev/console
	cat $LOG > /dev/console
	/sbin/poweroff -f
	exit 1
}

wait_for_starts 1
kill -9 "$(pgrep -f 'sleep 3600')"
wait_for_starts 2

printf "service restart test suite PASSED\n" > /dev/console
/sbin/poweroff -f
