# Build with tectonic (downloads acmart and packages on first run).
TECTONIC ?= tectonic
all: main.pdf
main.pdf: main.tex refs.bib $(wildcard figures/*)
	$(TECTONIC) --keep-logs main.tex
clean:
	rm -f main.pdf main.log main.aux main.bbl main.blg
.PHONY: all clean
