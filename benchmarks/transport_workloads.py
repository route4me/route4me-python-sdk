"""Offline pooled pagination and multipart uploads with deterministic replies."""

import io
import json
import time
from contextlib import contextmanager
from functools import partial
from urllib.parse import parse_qs, urlsplit

from request_workloads import DUMMY_KEY, InMemorySession
from route4me import Route4Me


PAGE_SIZE = 32


class TransferSession(InMemorySession):
    def __init__(self, size):
        super().__init__()
        rows = [{"id": n, "name": f"Contact {n}"} for n in range(size)]
        self.pages = {
            offset: json.dumps({"data": rows[offset:offset + PAGE_SIZE]}).encode()
            for offset in range(0, size, PAGE_SIZE)
        }
        self.delay = 0
        self.fail_upload = False
        self.collect = False
        self.transfers = []

    def send(self, request, **kwargs):
        response = super().send(request, **kwargs)
        if request.method == "GET":
            offset = int(parse_qs(urlsplit(request.url).query)["offset"][0])
            response._content = self.pages.get(offset, b'{"data":[]}')
        elif self.fail_upload:
            response.status_code = 503
            response._content = b'{"errors":["offline transfer failed"]}'
        else:
            response._content = b"uploaded"
        if self.collect:
            self.transfers.append({
                "method": request.method,
                "body_bytes": len(request.body or b""),
                "response_bytes": len(response.content),
            })
        if self.delay:
            time.sleep(self.delay)
        return response


@contextmanager
def transport_cases(size):
    session = TransferSession(size)
    upload = io.BytesIO(b"id,lat,lng\n" + b"1,0,0\n" * size)
    with upload, Route4Me(DUMMY_KEY, session=session, use_session=True, retry_count=2) as client:
        def first_page():
            return client.address_book_v5.get_address_book_contacts(offset=0, limit=PAGE_SIZE)["data"]

        def all_pages(delay=0):
            session.delay = delay
            try:
                rows = []
                while True:
                    page = client.address_book_v5.get_address_book_contacts(offset=len(rows), limit=PAGE_SIZE)["data"]
                    rows.extend(page)
                    if len(page) < PAGE_SIZE:
                        return rows
            finally:
                session.delay = 0

        def upload_file(fail=False):
            session.fail_upload = fail
            try:
                upload.seek(0)
                return client.file_uploading.upload_file(files={"strFilename": ("points.csv", upload)}, format="json")
            finally:
                session.fail_upload = False

        yield {
            "page_first": first_page,
            "page_all": all_pages,
            "page_all_delay_1ms": partial(all_pages, 0.001),
            "upload_multipart": upload_file,
            "upload_failed": partial(upload_file, True),
        }, session, upload


def transfer_counts(size):
    result = {}
    with transport_cases(size) as (cases, session, _):
        session.collect = True
        for name, operation in cases.items():
            if name == "page_all_delay_1ms":
                continue
            session.transfers = []
            operation()
            result[name] = session.transfers
    return result
