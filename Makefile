PREFIX ?= /usr/local
LIBDIR ?= /usr/lib/unlockctl

.PHONY: help install uninstall test lint clean

help:
	@echo "make install    install unlockctl and the systemd unit"
	@echo "make uninstall  remove it again"
	@echo "make test       run the unit tests"
	@echo "make lint       byte-compile every module"

install:
	./install.sh

uninstall:
	rm -f $(PREFIX)/bin/unlockctl
	rm -rf $(LIBDIR)
	rm -f /etc/systemd/system/unlockctl-apply.service
	systemctl daemon-reload || true

test:
	python3 -m unittest discover -s tests -t . -v

lint:
	python3 -m compileall -q unlockctl tests

clean:
	find . -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
	find . -name '*.pyc' -delete
