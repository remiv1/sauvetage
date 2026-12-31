"""Tests de la pagination des fragments de tableaux."""

from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from flask import Flask, url_for
from jinja2 import Environment, FileSystemLoader, select_autoescape


TEMPLATES = Path(__file__).resolve().parents[1] / "app_front" / "templates"


class TableParser(HTMLParser):
    """Relève les liens de pagination et leur position autour du tableau."""

    def __init__(self):
        super().__init__()
        self.order = []
        self.navigations = []
        self.navigation = None

    def handle_starttag(self, tag, attrs):
        """Traite le début d'une balise HTML."""
        attrs = dict(attrs)
        if tag == "nav" and attrs.get("class") == "pagination":
            self.order.append("nav")
            self.navigation = []
            self.navigations.append(self.navigation)
        elif tag == "table":
            self.order.append("table")
        elif tag == "button" and self.navigation is not None:
            self.navigation.append(attrs)

    def handle_endtag(self, tag):
        """Traite la fin d'une balise HTML."""
        if tag == "nav":
            self.navigation = None


@pytest.fixture
def templates():
    """Crée un environnement Jinja isolé pour les fragments."""
    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=select_autoescape(("html",)),
    )
    env.globals["url_for"] = lambda endpoint, **params: (
        f"/{endpoint}?{urlencode(params)}"
    )
    return env


CASES = [
    ("supplier/list", "supplier_htmx_list.supplier_table", "#supplier-table-wrapper",
     "#supplier-search-filters", {"id": 1}),
    ("order/list", "order_htmx_list.order_table", "#order-table-wrapper",
     "#order-search-filters", {"id": 1, "reference": "RET1", "status": "returned", "total_ht": 0}),
    ("stock/search", "stock_htmx_search.search_table", "#stock-table-wrapper",
     "#search-filters", {"id": 1}),
    ("admin/vat", "admin_vat.vat_table", "#vat-table-wrapper",
     "#vat-search-filters", {"id": 1, "rate": 0}),
    ("admin/users", "admin_users.users_table", "#users-table-wrapper",
     "#users-search-filters", {"username": "test", "nb_failed_logins": 0}),
    ("admin/logs", "admin_logs.logs_table", "#logs-table-wrapper", None, {"_id": "1"}),
]


@pytest.mark.parametrize("path,endpoint,target,filters,item", CASES)
@pytest.mark.parametrize("page", [1, 10, 20])
def test_pagination_autour_du_tableau(templates, path, endpoint, target, filters, item, page): # pylint: disable=W0621,W0613,R0913,R0917
    """Les deux paginations proposent les mêmes liens et conservent leurs filtres."""
    context = {
        "items": [item], "total": 200, "per_page": 10, "page": page,
        "permission_labels": {}, "log_type": "logs", "selected_level": "ERROR",
        "selected_method": "GET", "selected_status": "4xx", "user_id": "nom&test",
        "year": 2026,
    }
    html = templates.get_template(f"htmx_templates/{path}/table.html").render(**context)
    parsed = TableParser()
    parsed.feed(html)

    assert parsed.order == ["nav", "table", "nav"]
    assert parsed.navigations[0] == parsed.navigations[1]
    buttons = parsed.navigations[0]
    pages = []
    for button in buttons:
        url = urlsplit(button["hx-get"])
        query = parse_qs(url.query, keep_blank_values=True)
        assert url.path == f"/{endpoint}"
        assert button["hx-target"] == target
        assert button["hx-swap"] == "innerHTML"
        assert button.get("hx-include") == filters
        pages.append(int(query["page"][0]))
        if filters is None:
            assert {key: query[key][0] for key in
                    ("log_type", "level", "method", "status", "user_id", "year")} == {
                        "log_type": "logs", "level": "ERROR", "method": "GET",
                        "status": "4xx", "user_id": "nom&test", "year": "2026",
                    }
    assert page not in pages
    if page > 1:
        assert pages[0] == page - 1
        assert pages.count(page - 1) == 2
    if page < 20:
        assert pages[-1] == page + 1
        assert pages.count(page + 1) == 2
    assert 'aria-current="page"' in html
    assert 'class="page-ellipsis"' in html


@pytest.mark.parametrize("path,endpoint,target,filters,item", CASES)
@pytest.mark.parametrize("items,total", [([], 0), (None, 1)])
def test_pagination_masquee_sans_plusieurs_pages(
    templates, path, endpoint, target, filters, item, items, total # pylint: disable=W0621,W0613
):
    """Aucune navigation n'est affichée pour zéro ou une seule page."""
    html = templates.get_template(f"htmx_templates/{path}/table.html").render(
        items=[item] if items is None else items, total=total, per_page=10, page=1,
        permission_labels={}, log_type="logs", selected_level="", selected_method="",
        selected_status="", user_id="", year="",
    )
    parsed = TableParser()
    parsed.feed(html)
    assert not parsed.navigations


def test_pagination_journaux_avec_url_flask(templates):
    """Les paramètres des journaux restent correctement encodés par Flask."""
    app = Flask(__name__)
    app.add_url_rule("/logs/table", endpoint="admin_logs.logs_table", view_func=lambda: "")
    templates.globals["url_for"] = url_for
    with app.test_request_context():
        html = templates.from_string(
            '{% from "common/pagination.html" import pagination %}'
            '{{ pagination(1, 2, "admin_logs.logs_table", "#logs", '
            'params={"user_id": "nom&test", "year": 2026}) }}'
        ).render()

    parsed = TableParser()
    parsed.feed(html)
    for button in parsed.navigations[0]:
        query = parse_qs(urlsplit(button["hx-get"]).query)
        assert query == {"page": ["2"], "user_id": ["nom&test"], "year": ["2026"]}
