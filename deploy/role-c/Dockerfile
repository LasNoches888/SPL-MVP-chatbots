FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/sdk/python:/app
WORKDIR /app
COPY sdk/python /app/sdk/python
COPY role_c /app/role_c
COPY scripts/role_c_tests.py /app/scripts/role_c_tests.py
COPY tests/role_c /app/tests/role_c
RUN chmod -R a+rX /app && \
    python -c "import pathlib,hashlib,json; r=pathlib.Path('/app'); m={str(p.relative_to(r)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(r.rglob('*.py'))}; (r/'role-c-manifest.json').write_text(json.dumps(m,sort_keys=True))"
USER 1000:1000
ENTRYPOINT ["python", "-m", "role_c.entrypoint"]
CMD ["python", "scripts/role_c_tests.py"]
