from datetime import date
from unittest.mock import patch
from uuid import uuid4

from django.test import LiveServerTestCase, override_settings
from playwright.sync_api import expect, sync_playwright

from tasting_project import identity, models, services


AUTH_STUB = """
window.supabase = { createClient: (_url, _key, options) => {
    let session = null;
    let listener = () => {};
    return { auth: {
        onAuthStateChange: (callback) => { listener = callback; },
        getSession: async () => ({ data: { session }, error: null }),
        signInWithPassword: async () => {
            session = { access_token: "test-token", user: { is_anonymous: false } };
            listener("SIGNED_IN", session);
            return { error: null };
        }
    } };
} };
"""

MERGE_AUTH_STUB = """
window.supabase = { createClient: (_url, _key, options) => {
    let session = null;
    let listener = () => {};
    const profile = { access_token: "profile-token", refresh_token: "refresh", user: { is_anonymous: false } };
    const guest = { access_token: "guest-token", user: { is_anonymous: true } };
    return { auth: {
        onAuthStateChange: (callback) => { listener = callback; },
        getSession: async () => ({ data: { session }, error: null }),
        signInAnonymously: async () => {
            session = guest; listener("SIGNED_IN", session); return { error: null };
        },
        signInWithPassword: async () => {
            session = profile; listener("SIGNED_IN", session); return { error: null };
        },
        setSession: async () => {
            session = profile; listener("SIGNED_IN", session); return { error: null };
        },
        stopAutoRefresh: () => {}
    } };
} };
"""


@override_settings(
    DEBUG=True, SUPABASE_URL="https://example.test", SUPABASE_PUBLISHABLE_KEY="test",
    STATIC_URL="/static/", MEDIA_URL="/media/",
)
class BrowserWorkflowTests(LiveServerTestCase):
    def test_guest_merges_a_conflicting_rating_using_profile_sign_in(self):
        # S-024 through S-028: browser selection and merge commit.
        host = models.Person.objects.create(name="Host")
        profile = identity.VerifiedIdentity(uuid4(), False, uuid4())
        guest_identity = identity.VerifiedIdentity(uuid4(), True, uuid4())
        models.Identity.objects.create(subject=profile.subject, person=host)
        if not models.DefaultCriterion.objects.exists():
            models.DefaultCriterion.objects.create(name="Aroma")
        event = services.create_event(
            host, title="Tasting", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        guest = services.join_as_guest(event.pk, guest_identity)
        beer = services.add_beer(event.pk, host, name="First")
        services.add_beer(event.pk, host, name="Second")
        services.start_event(event.pk, host)
        criterion = event.criteria.order_by("pk").first()
        services.open_beer(event.pk, host, beer.pk)
        services.open_beer(event.pk, guest, beer.pk)
        services.set_rating(event.pk, host, beer.pk, criterion.pk, 3)
        services.set_rating(event.pk, guest, beer.pk, criterion.pk, 9)

        def verify(_url, _key, token):
            return {"guest-token": guest_identity, "profile-token": profile}[token]

        with patch("tasting_project.api.identity.verify_access_token", side_effect=verify):
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    page = browser.new_page()
                    page.add_init_script(MERGE_AUTH_STUB)
                    page.route("https://cdn.jsdelivr.net/**", lambda route: route.abort())
                    page.goto(f"{self.live_server_url}/events/{event.pk}/")
                    page.locator("#guest-start").click()
                    expect(page.locator("#guest-conversion")).to_be_visible()
                    page.locator("#merge-email").fill("host@example.test")
                    page.locator("#merge-password").fill("password")
                    page.locator("#merge-login-form button").click()
                    conflicts = page.locator("#merge-conflicts")
                    expect(conflicts).to_contain_text("Merging into profile: Host")
                    conflicts.locator("select").select_option("guest")
                    expect(conflicts.locator("select")).to_have_value("guest")
                    conflicts.get_by_role("button", name="Complete merge").click()
                    expect(page.locator("#status")).to_have_text("Guest participation merged into your profile.")
                    expect(page.locator("#person-name")).to_have_text("Host")
                finally:
                    browser.close()
        self.assertEqual(event.participants.count(), 1)
        self.assertEqual(models.Rating.objects.get(
            visit__beer=beer, visit__participation__person=host, criterion=criterion
        ).score, 9)

    def test_zoomed_layout_on_desktop_and_emulated_mobile_browsers(self):
        # S-090, S-095, R-096: exercise a 200% CSS-scale approximation.
        subject, session = uuid4(), uuid4()
        person = models.Person.objects.create(name="Viewer")
        models.Identity.objects.create(subject=subject, person=person)
        models.SystemConfiguration.objects.get_or_create(pk=1, defaults={"timezone": "UTC"})
        if not models.DefaultCriterion.objects.exists():
            models.DefaultCriterion.objects.create(name="Aroma")
        services.create_event(
            person, title="Tasting", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        verified = identity.VerifiedIdentity(subject, False, session)
        with patch("tasting_project.api.identity.verify_access_token", return_value=verified):
            with sync_playwright() as playwright:
                cases = (
                    ("desktop", playwright.chromium, {"viewport": {"width": 1024, "height": 768}}),
                    ("android", playwright.chromium, playwright.devices["Pixel 7"]),
                    ("ios", playwright.webkit, playwright.devices["iPhone 13"]),
                )
                for name, engine, options in cases:
                    with self.subTest(device=name):
                        browser = engine.launch()
                        try:
                            page = browser.new_page(**options)
                            page.add_init_script(AUTH_STUB)
                            page.route("https://cdn.jsdelivr.net/**", lambda route: route.abort())
                            page.goto(self.live_server_url)
                            page.evaluate("document.body.style.zoom = '2'")
                            page.locator("#email").fill("viewer@example.test")
                            page.locator("#password").fill("password")
                            page.locator("#login-form button[type=submit]").click()
                            page.get_by_role("button", name="View event").click()
                            expect(page.locator("#event-detail")).to_contain_text("Tasting")
                            self.assertLessEqual(
                                page.evaluate("document.documentElement.scrollWidth"),
                                page.evaluate("document.documentElement.clientWidth") + 1,
                            )
                        finally:
                            browser.close()

    @override_settings(INITIAL_ADMIN_TOKEN="a-test-token-of-more-than-32-characters")
    def test_operator_is_prompted_to_initialize_first_administrator(self):
        # S-018, S-031
        subject, session = uuid4(), uuid4()
        person = models.Person.objects.create(name="Operator")
        models.Identity.objects.create(subject=subject, person=person)
        verified = identity.VerifiedIdentity(subject, False, session)
        with patch("tasting_project.api.identity.verify_access_token", return_value=verified):
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    page = browser.new_page()
                    page.add_init_script(AUTH_STUB)
                    page.route("https://cdn.jsdelivr.net/**", lambda route: route.abort())
                    page.goto(self.live_server_url)
                    page.locator("#email").fill("operator@example.test")
                    page.locator("#password").fill("password")
                    page.locator("#login-form button[type=submit]").click()
                    expect(page.locator("#initial-administrator")).to_be_visible()
                    page.locator("#initial-admin-token").fill("a-test-token-of-more-than-32-characters")
                    page.locator("#initial-admin-timezone").fill("UTC")
                    page.locator("#initial-administrator-form button").click()
                    expect(page.locator("#status")).to_have_text("Initial administrator configured.")
                    expect(page.locator("#initial-administrator")).to_be_hidden()
                    expect(page.locator("#administration")).to_be_visible()
                finally:
                    browser.close()
        person.refresh_from_db()
        self.assertTrue(person.is_administrator)

    def test_administrator_can_view_event_and_rate_a_beer(self):
        # S-034, S-060, S-064 and administrator profile management.
        subject, session = uuid4(), uuid4()
        host = models.Person.objects.create(name="Host", is_administrator=True)
        member = models.Person.objects.create(name="Member")
        models.Identity.objects.create(subject=subject, person=host)
        models.SystemConfiguration.objects.get_or_create(pk=1, defaults={"timezone": "UTC"})
        if not models.DefaultCriterion.objects.exists():
            models.DefaultCriterion.objects.create(name="Aroma")
        event = services.create_event(
            host, title="Tasting", date=date(2026, 12, 1),
            location="Home", timezone_name="UTC",
        )
        beer = services.add_beer(event.pk, host, name="First")
        services.add_beer(event.pk, host, name="Second")
        services.join_event(event.pk, member)
        services.start_event(event.pk, host)
        criterion_id = event.criteria.order_by("pk").first().pk
        verified = identity.VerifiedIdentity(subject, False, session)
        with patch("tasting_project.api.identity.verify_access_token", return_value=verified):
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    page = browser.new_page(viewport={"width": 375, "height": 800})
                    page.add_init_script(AUTH_STUB)
                    page.route("https://cdn.jsdelivr.net/**", lambda route: route.abort())
                    page.goto(self.live_server_url)
                    page.locator("#email").fill("host@example.test")
                    page.locator("#password").fill("password")
                    page.locator("#login-form button[type=submit]").click()
                    expect(page.locator("#admin-profiles")).to_contain_text("Host")
                    page.get_by_role("button", name="View event").click()
                    expect(page.locator("#event-detail")).to_contain_text("Leaderboard")
                    page.get_by_role("button", name="Show invitation QR code").click()
                    expect(page.locator("img.event-qr")).to_be_visible()
                    card = page.locator("#event-detail article").filter(has_text="First")
                    card.get_by_role("button", name="Rate beer").click()
                    select = card.locator(".ratings select").first
                    expect(select).to_have_value("5")
                    select.select_option("8")
                    expect(page.locator("#status")).to_have_text("Submitted successfully.")
                    pattern = f"**/api/events/{event.pk}/beers/{beer.pk}/rate/"
                    page.route(pattern, lambda route: route.abort())
                    select.select_option("7")
                    expect(page.locator("#status")).to_contain_text("Saved locally.")
                    board_pattern = f"**/api/events/{event.pk}/leaderboard/"
                    page.route(board_pattern, lambda route: route.abort())
                    page.get_by_role("button", name="Refresh leaderboard").click()
                    expect(page.locator("#status")).to_contain_text("Locally saved entries will attempt to update")
                    page.unroute(board_pattern)
                    page.unroute(pattern)
                    select.select_option("9")
                    expect(page.locator("#status")).to_have_text("Submitted successfully.")
                    self.assertNotIn("criterion_id", page.evaluate("decodeURIComponent(document.cookie)"))
                    page.evaluate("window.dispatchEvent(new Event('online'))")
                    expect(page.locator("#status")).to_have_text("Submitted successfully.")
                    page.route(pattern, lambda route: route.abort())
                    select.select_option("6")
                    expect(page.locator("#status")).to_contain_text("Saved locally.")
                    response = page.request.post(
                        f"{self.live_server_url}/api/events/{event.pk}/criteria/{criterion_id}/weight/",
                        headers={"Authorization": "Bearer test-token"}, data={"weight": 6},
                    )
                    self.assertEqual(response.status, 200)
                    page.unroute(pattern)
                    page.evaluate("window.dispatchEvent(new Event('online'))")
                    expect(page.locator("#status")).to_be_empty()
                    page.get_by_role("button", name="View event").click()
                    expect(page.locator("#event-detail")).to_contain_text("(weight 6)")
                    card = page.locator("#event-detail article").filter(has_text="First")
                    card.get_by_role("button", name="Rate beer").click()
                    decline_pattern = f"**/api/events/{event.pk}/beers/{beer.pk}/decline/"
                    page.route(decline_pattern, lambda route: route.abort())
                    card.get_by_role("button", name="Decline entire beer").click()
                    expect(page.locator("#status")).to_contain_text("Saved locally.")
                    expect(card.get_by_role("button", name="Rate this beer")).to_be_visible()
                    page.unroute(decline_pattern)
                    page.evaluate("window.dispatchEvent(new Event('online'))")
                    expect(page.locator("#status")).to_have_text("Locally saved entry submitted successfully.")
                    add_pattern = f"**/api/events/{event.pk}/beers/"
                    def lose_response(route):
                        route.fetch()
                        route.abort()
                    page.route(add_pattern, lose_response)
                    form = page.locator("#event-detail > form.beer-edit-form")
                    form.locator("input[name=name]").fill("Third")
                    form.get_by_role("button", name="Add beer").click()
                    expect(page.locator("#status")).to_contain_text("Saved locally.")
                    page.unroute(add_pattern)
                    page.evaluate("window.dispatchEvent(new Event('online'))")
                    expect(page.locator("#status")).to_have_text("Locally saved entry submitted successfully.")
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"),
                        page.evaluate("document.documentElement.clientWidth"),
                    )
                finally:
                    browser.close()
        self.assertTrue(models.Rating.objects.filter(
            visit__beer=beer, visit__participation__person=host, score=9
        ).exists())
        self.assertTrue(models.BeerVisit.objects.get(
            beer=beer, participation__person=host
        ).declined)
        self.assertEqual(models.Beer.objects.filter(event=event, name="Third").count(), 1)
