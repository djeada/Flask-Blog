"""Run separately from the in-memory API tests against a migrated, live blog."""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

ROOT = Path(__file__).resolve().parents[1]
# Deliberately different from the demo password so a broken bootstrap fails login.
ADMIN_PASSWORD = "editorial-test-only"


@pytest.fixture(scope="module")
def blog(tmp_path_factory):
    work = tmp_path_factory.mktemp("editorial")
    database = f"sqlite:///{work / 'blog.db'}"
    env = dict(
        os.environ,
        ENVIRONMENT="test",
        SECRET_KEY="local-editorial-test-key",
        SESSION_COOKIE_SECURE="false",
        BLOG_DATABASE_URL=database,
        ALEMBIC_DATABASE_URL=database,
        BLOG_ADMIN_USERNAME="admin",
        BLOG_ADMIN_PASSWORD=ADMIN_PASSWORD,
        BLOG_SEED_DEMO="true",
    )
    # Keep both processes away from the developer's .env and database.
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ROOT / "alembic.ini"), "upgrade", "head"],
        cwd=work,
        env=env,
        check=True,
        timeout=60,
    )
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        "main:app",
        "--app-dir",
        str(ROOT / "src"),
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--no-use-colors",
    ]
    log = work / "uvicorn.log"
    with (
        log.open("wb") as output,
        subprocess.Popen(
            command,
            cwd=work,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        ) as server,
    ):
        try:
            deadline = time.monotonic() + 30
            while server.poll() is None and time.monotonic() < deadline:
                # Uvicorn reports the OS-assigned port after application startup.
                match = re.search(r"Uvicorn running on (http://127\.0\.0\.1:\d+)", log.read_text(errors="replace"))
                if match:
                    yield match[1]
                    return
                time.sleep(0.05)
            pytest.fail(f"Blog failed to start:\n{log.read_text(errors='replace')}")
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()


def login(page: Page, blog: str, username: str, password: str):
    page.goto(blog)
    expect(page.get_by_role("heading", name="Latest posts")).to_be_visible()
    page.get_by_role("link", name="Log in").click()
    page.get_by_label("Username").fill(username)
    page.get_by_label("Password").fill(password)
    page.get_by_role("button", name="Log in").click()
    admin = page.get_by_role("link", name="Admin", exact=True)
    expect(admin).to_be_visible()
    admin.click()
    expect(page.get_by_text(f"Signed in as {username}")).to_be_visible()


def draft_row(page: Page, title: str):
    page.get_by_label("Search by title").fill(title)
    page.get_by_role("button", name="Filter", exact=True).click()
    row = page.get_by_role("row").filter(has_text=title)
    expect(row.get_by_text("Draft", exact=True)).to_be_visible()
    return row


def test_publish_from_draft(page: Page, new_context, blog):
    login(page, blog, "admin", ADMIN_PASSWORD)
    page.get_by_role("link", name="New post").click()
    page.get_by_label("Title").fill("Editorial draft")
    page.get_by_label("Body (Markdown)").fill("Unpublished text")
    page.get_by_label("Status").select_option("draft")
    page.get_by_role("button", name="Create post").click()

    row = draft_row(page, "Editorial draft")
    detail = blog + row.get_by_role("link", name="Editorial draft").get_attribute("href")
    reader = new_context().new_page()
    reader.goto(f"{blog}/?per_page=50")
    expect(reader.get_by_role("link", name="Editorial draft")).to_have_count(0)
    assert reader.goto(detail).status == 404

    row.get_by_role("link", name="Edit", exact=True).click()
    expect(page.get_by_label("Body (Markdown)")).to_have_value("Unpublished text")
    page.get_by_label("Title").fill("Editorial release")
    page.get_by_label("Body (Markdown)").fill("Final article text")
    page.get_by_role("button", name="Save changes").click()
    edited = draft_row(page, "Editorial release")
    assert reader.goto(detail).status == 404

    edited.get_by_role("link", name="Edit", exact=True).click()
    expect(page.get_by_label("Body (Markdown)")).to_have_value("Final article text")
    page.get_by_label("Status").select_option("published")
    page.get_by_role("button", name="Save changes").click()
    expect(page).to_have_url(f"{blog}/admin/posts")

    reader.goto(f"{blog}/?per_page=50")
    reader.get_by_role("link", name="Editorial release").click()
    expect(reader).to_have_url(detail)
    expect(reader.get_by_role("heading", name="Editorial release")).to_be_visible()
    expect(reader.get_by_text("Final article text")).to_be_visible()
    page.get_by_role("button", name="Log out").click()
    page.goto(f"{blog}/admin")
    expect(page.get_by_role("button", name="Log in")).to_be_visible()


def test_contributor_cannot_publish_or_edit_another_users_post(page: Page, blog):
    login(page, blog, "contributor", "contributor123")
    page.get_by_role("link", name="New post").click()
    # Exercise server-side checks with a real session and the form's CSRF token.
    token = page.locator('form[action="/admin/posts"] input[name="csrf_token"]').input_value()
    form = {"title": "Not allowed", "body": "Attempted change", "status": "published", "csrf_token": token}
    publish = page.request.post(f"{blog}/admin/posts", form=form)
    assert publish.status == 403
    assert "cannot publish" in publish.text()

    page.goto(f"{blog}/?per_page=50")
    original = page.get_by_role("link", name="Welcome to the API demo").get_attribute("href")
    edit = page.request.post(f"{blog}/admin{original}", form=form)
    assert edit.status == 403
    assert "cannot edit" in edit.text()
    page.goto(blog + original)
    expect(page.get_by_role("heading", name="Welcome to the API demo")).to_be_visible()
