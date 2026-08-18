.PHONY: setup build report run test verify clean all

setup:          ## install python deps (ffmpeg must already be on PATH)
	pip install -r requirements.txt

build:          ## ingest the 3 CSVs -> db/consultbae.db
	python -m src.pipeline build

report:         ## regenerate DATA_ISSUES.md from the database
	python -m src.pipeline report

run:            ## start the audio app + API on :5000
	python -m app.server

test:           ## unit + end-to-end tests
	python -m pytest tests -q

verify:         ## run the n8n Code nodes against the live API
	node n8n/verify_code_nodes.mjs --live

all: build report test

clean:
	rm -f db/consultbae.db db/*.db-wal db/*.db-shm
	rm -rf .pytest_cache **/__pycache__
