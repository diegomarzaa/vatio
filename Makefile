PREFIX ?= /usr/local
LIBEXECDIR ?= $(PREFIX)/libexec
PY := $(shell [ -x /usr/bin/python3 ] && echo /usr/bin/python3 || echo python3)

.PHONY: test lint sync-icons deb ego-zip install uninstall clean

test:
	$(PY) -m py_compile vatio/*.py vatio/providers/*.py vatio/ui/*.py tests/*.py system/vatio-helper
	$(PY) -m unittest discover -s tests -v

lint:
	@command -v node >/dev/null && node --input-type=module --check < extension/vatio@vatio.github.io/extension.js || true
	@command -v appstreamcli >/dev/null && appstreamcli validate --no-net data/io.github.vatio.Vatio.metainfo.xml || true
	@command -v xmllint >/dev/null && xmllint --noout system/io.github.vatio.helper.policy.in data/io.github.vatio.Vatio.metainfo.xml || true

sync-icons:
	cp -f data/icons/*-symbolic.svg extension/vatio@vatio.github.io/icons/

deb: sync-icons
	./packaging/deb/build-deb.sh

ego-zip: sync-icons
	./packaging/ego/pack.sh

install:
	./install.sh

uninstall:
	./uninstall.sh

clean:
	rm -rf build dist *.egg-info
