"""Tests de validation du parsing Dilicom ONIX."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from onixlib import Notice, Product
from dilicom_parser.transport.exceptions import DilicomConnectionError, DilicomSFTPError

from db_models.objects import VatRate, GeneralObjects, DilicomReferencial, ObjectPrices
from db_models.repositories.objects import ObjectsRepository
from db_models.repositories.stocks.dilicom import DilicomReferencialRepository
from db_models.services.dilicom import DilicomService


@pytest.mark.parametrize("failure_stage", ["connection", "upload", "close", None])
def test_dilicom_send_updates_marks_only_uploaded_references(
    failure_stage: str | None,
) -> None:
    """Seul un dépôt réussi synchronise les lignes incluses dans le fichier."""
    reference = DilicomReferencial(
        ean13="9782362563560", gln13="1234567890123",
        create_ref=True, delete_ref=False, dilicom_synced=False,
    )
    other_reference = DilicomReferencial(
        ean13="9782362563560", gln13="1234567890123",
        create_ref=False, delete_ref=True, dilicom_synced=False,
    )
    session = MagicMock(spec=Session)
    session.execute.return_value.scalars.return_value.all.return_value = [reference]
    connector = MagicMock()
    connector.config.username = "TEST"
    connector.__enter__.return_value = connector
    connector.__exit__.return_value = False

    def upload(content: bytes, remote_path: str) -> None:
        assert reference.dilicom_synced is False
        session.commit.assert_not_called()
        assert content == f"BEGIN|MAJREF|\n{reference.to_pipe()}\n".encode("utf-8")
        assert remote_path.startswith("I/TEST_MVT-REF_")
        if failure_stage == "upload":
            raise DilicomSFTPError("Transfert interrompu")

    connector.upload_from_memory.side_effect = upload
    if failure_stage == "connection":
        connector.__enter__.side_effect = DilicomConnectionError("Connexion interrompue")
    elif failure_stage == "close":
        connector.__exit__.side_effect = DilicomSFTPError("Fermeture interrompue")

    service = object.__new__(DilicomService)
    service.session = session
    service.connect = connector
    service.dilicom_referencial_repo = MagicMock(spec=DilicomReferencialRepository)

    if failure_stage is not None:
        with pytest.raises((DilicomConnectionError, DilicomSFTPError)):
            service.send_updates()
        assert reference.dilicom_synced is False
        session.commit.assert_not_called()
    else:
        service.send_updates()
        assert reference.dilicom_synced is True
        session.commit.assert_called_once_with()
    assert other_reference.dilicom_synced is False
    service.dilicom_referencial_repo.update_status.assert_not_called()
    session.execute.assert_called_once()


@pytest.mark.parametrize("to_file", [False, True])
def test_dilicom_build_refel_does_not_mark_references_synced(
    to_file: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """La génération seule du référentiel ne vaut pas confirmation du dépôt."""
    monkeypatch.chdir(tmp_path)
    reference = DilicomReferencial(
        ean13="9782362563560", gln13="1234567890123",
        create_ref=True, delete_ref=False, dilicom_synced=False,
    )
    session = MagicMock(spec=Session)
    session.execute.return_value.scalars.return_value.all.return_value = [reference]
    service = object.__new__(DilicomService)
    service.session = session
    service.dilicom_referencial_repo = MagicMock(spec=DilicomReferencialRepository)

    content = service._build_refel_content(to_file=to_file)  # pylint: disable=W0212

    expected = f"BEGIN|MAJREF|\n{reference.to_pipe()}\n"
    if to_file:
        assert content is True
        assert (tmp_path / "refel.txt").read_text(encoding="utf-8") == expected
    else:
        assert content == expected
    assert reference.dilicom_synced is False
    session.commit.assert_not_called()
    service.dilicom_referencial_repo.update_status.assert_not_called()


def test_dilicom_fetch_returns_streams_onix_products_and_cleans_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Le retour ONIX passe par l'itérateur streaming et nettoie les fichiers préparés."""
    downloaded_file = tmp_path / "DIF123456789.zip.rdy"
    downloaded_file.touch()
    extracted_file = tmp_path / "DIF123456789" / "123456789.xml"
    extracted_file.parent.mkdir()
    extracted_file.touch()

    product = cast(Product, SimpleNamespace())
    classifier = MagicMock()
    classifier.file_list = [extracted_file]
    classifier.classify.return_value = classifier
    classifier.parse.return_value = {}
    classifier.count_by_type.return_value = {"onix": 1}
    classifier.get_files_by_type.return_value = [SimpleNamespace(source_path=extracted_file)]
    classifier.iter_onix_products.return_value = iter([product])
    monkeypatch.setattr(
        "db_models.services.dilicom.base.FilesClassifier",
        lambda file_list, streaming_option: classifier,
    )

    connector = MagicMock()
    connector.__enter__.return_value = connector
    connector.__exit__.return_value = False
    connector.download_all.return_value = [downloaded_file]
    service = object.__new__(DilicomService)
    service.connect = connector
    monkeypatch.setattr(service, "_clear_directory", lambda _: None)
    monkeypatch.setattr(service, "refresh_vat_rate_cache", lambda: None)

    general_object = SimpleNamespace(ean13="9782362563560")
    book = object()
    metadata = object()
    values = {
        "general_object": general_object,
        "book": book,
        "obj_metadatas": metadata,
        "object_prices": [],
    }
    get_values = MagicMock(return_value=values)
    update_synced = MagicMock()
    monkeypatch.setattr(service, "_get_values_from_onix", get_values)
    monkeypatch.setattr(service, "_update_synced", update_synced)
    service.objects_repo = MagicMock()

    service.fetch_returns()

    classifier.iter_onix_products.assert_called_once_with()
    get_values.assert_called_once_with(product)
    service.objects_repo.save_or_update_from_object.assert_called_once_with(
        general_object=general_object,
        book=book,
        obj_metadatas=metadata,
        object_price=[],
    )
    service.objects_repo.commit_object.assert_called_once_with()
    update_synced.assert_called_once_with(["9782362563560"])
    assert not downloaded_file.exists()
    assert not extracted_file.exists()


def test_dilicom_update_books_preserves_xml_path_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Les appels historiques continuent de traiter des chemins XML."""
    book_file = tmp_path / "123456789.xml"
    products = [cast(Product, SimpleNamespace())]
    parse_notice = MagicMock(return_value=SimpleNamespace(products=products))
    update_products = MagicMock()
    monkeypatch.setattr("db_models.services.dilicom.base.Notice.parse_full", parse_notice)
    service = object.__new__(DilicomService)
    monkeypatch.setattr(service, "_update_onix_products", update_products)

    service._update_books([book_file])  # pylint: disable=W0212

    parse_notice.assert_called_once_with(book_file, version="3.0")
    update_products.assert_called_once_with(products, source_name=book_file.name)


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("Un texte sans HTML.", "Un texte sans HTML."),
        ("Une ligne\n\nUne autre ligne", "Une ligne\n\nUne autre ligne"),
        ("<p>Un <strong>livre</strong> illustré.</p>", "Un livre illustré."),
        ("<p>Premier paragraphe.</p><p>Second<br/>Suite.</p>",
         "Premier paragraphe.\nSecond\nSuite."),
        ("<div>Un &amp; deux&nbsp;: &#233;.</div>", "Un & deux : é."),
        ("Un &amp; deux", "Un & deux"),
        ("Un prix < 10 et > 5", "Un prix < 10 et > 5"),
        ("<p></p>", ""),
        ("", ""),
        (None, None),
    ],
)
def test_dilicom_cleans_onix_description(
    description: str | None,
    expected: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L'import ONIX conserve le texte et les paragraphes sans les balises HTML."""
    product = cast(Product, SimpleNamespace(
        title="Livre",
        isbn="9782362563560",
        collateral=SimpleNamespace(description=description),
        authors=[],
    ))
    service = object.__new__(DilicomService)
    monkeypatch.setattr(
        service,
        "_extract_price_and_vat_from_onix",
        lambda product: {"price_ht": 0.0, "vat_rate": 0.0},
    )

    book = service._build_book_from_onix(product)  # pylint: disable=W0212

    assert book.description == expected


def test_dilicom_imports_imprint_and_single_collection_keyword(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L'ImprintName devient l'éditeur et les collections ne créent qu'un mot-clé."""
    title_details = [
        SimpleNamespace(
            title_element=[SimpleNamespace(title_text="Docs/récits/essais")]
        ),
        SimpleNamespace(
            title_element=[SimpleNamespace(title_text="DOC RECIT ESSAI")]
        ),
    ]
    raw_product = SimpleNamespace(
        product_identifier=[],
        publishing_detail=SimpleNamespace(
            imprint=SimpleNamespace(imprint_name="Éditions Exemple")
        ),
        descriptive_detail=SimpleNamespace(
            collection=[
                SimpleNamespace(title_detail=title_details),
                SimpleNamespace(
                    title_detail=[
                        SimpleNamespace(
                            title_element=[SimpleNamespace(title_text="DOCS/RECITS/ESSAIS")]
                        )
                    ]
                ),
            ],
            extent=[],
            measure=[],
        ),
    )
    product = cast(
        Product,
        SimpleNamespace(
            title="Livre",
            isbn="9782362563560",
            publisher=SimpleNamespace(gln="1234567890123"),
            editor=SimpleNamespace(gln="9876543210123", name="Ancien nom éditeur"),
            collateral=SimpleNamespace(description=None),
            authors=[],
            _raw=raw_product,
        ),
    )
    service = object.__new__(DilicomService)
    supplier = SimpleNamespace(id=1, name="Diffuseur")
    service.supplier_repo = MagicMock()
    service.supplier_repo.get_by_gln13.side_effect = lambda gln: (
        supplier if gln == "1234567890123" else None
    )
    monkeypatch.setattr(
        service,
        "_extract_price_and_vat_from_onix",
        lambda _: {"price_ht": 10.0, "vat_rate": 5.5},
    )
    monkeypatch.setattr(service, "_extract_prices_and_vats_from_onix", lambda _: [])
    monkeypatch.setattr(service, "_extract_publication_year_from_onix", lambda _: None)
    monkeypatch.setattr(service, "_get_vat_rate_id", lambda _: None)

    values = service._get_values_from_onix(product)  # pylint: disable=W0212

    assert values is not None
    assert values["book"].editor == "Éditions Exemple"
    metadata = values["obj_metadatas"].semistructured_data
    assert metadata["collection"] == "Docs/récits/essais"
    assert "collections" not in metadata


def test_price_ht_uses_taxable_amount_when_present() -> None:
    """Le prix HT doit être la base taxable quand ONIX fournit un montant taxable."""
    product = Notice.parse_full(
        Path("tests/back/fixtures/dilicom/in/DIF499492052/499492052.xml"),
        version="3.0",
    ).products[0]

    service = object.__new__(DilicomService)
    data = service._extract_price_and_vat_from_onix(product)    # pylint: disable=W0212

    assert data["price_ht"] == 7.58
    assert data["vat_rate"] == 5.5


def test_dilicom_extracts_price_effective_date() -> None:
    """La date ONIX de rôle 14 doit devenir la date d'effet du prix."""
    raw_price = SimpleNamespace(
        tax=[],
        price_type=SimpleNamespace(value="04"),
        price_amount=SimpleNamespace(value="169.00"),
        price_date=[
            SimpleNamespace(
                price_date_role=SimpleNamespace(value="14"),
                date=SimpleNamespace(value="20260201"),
            )
        ],
    )
    raw_product = SimpleNamespace(
        product_supply=[SimpleNamespace(supply_detail=[SimpleNamespace(price=[raw_price])])]
    )

    service = object.__new__(DilicomService)
    entries = service._extract_raw_price_entries(raw_product)  # pylint: disable=W0212

    assert entries == [{"price_ht": 169.0, "vat_rate": 0.0, "from_date": date(2026, 2, 1)}]


def test_reproduces_dif499492052_price_year_and_metadata() -> None:
    """
    Le fichier réel de régression doit garder le prix HT, l’année et les métadonnées
    ONIX sans images.
    """
    product = Notice.parse_full(
        Path("tests/back/fixtures/dilicom/in/DIF499492052/499492052.xml"),
        version="3.0",
    ).products[0]

    service = object.__new__(DilicomService)
    service.supplier_repo = type(   # type: ignore
        "S",
        (),
        {
            "get_by_gln13": lambda self,
            gln: type(
                "Supplier",
                (),
                {
                    "id": 1,
                    "name": "Supplier"
                }
            )()
        }
    )()
    service.objects_repo = type(   # type: ignore
        "O",
        (),
        {
            "get_current_vat_rates": lambda self: {5.5: 2}
        }
    )()
    service.refresh_vat_rate_cache = lambda: None
    service.vat_rates_by_value = {5.5: 2}

    data = service._extract_price_and_vat_from_onix(product)  # pylint: disable=W0212
    assert data["price_ht"] == 7.58
    assert data["vat_rate"] == 5.5

    publication_year = service._extract_publication_year_from_onix(product)  # pylint: disable=W0212
    assert publication_year == 2021

    onix_data = service._get_values_from_onix(product)  # pylint: disable=W0212
    assert onix_data is not None
    assert onix_data["book"].pages == 80

    metadata = service._get_metadatas_from_onix(product)  # pylint: disable=W0212
    assert metadata["langue"] in {"français", "fre", "fr"}
    assert not any("cover" in key.lower() or "image" in key.lower() for key in metadata)


def test_dilicom_fixture_extracts_language_dimensions_and_weight_metadata() -> None:
    """
    La fixture ONIX doit remonter les métadonnées explicites de langue,
    dimensions et poids.
    """
    product = Notice.parse_full(
        Path("tests/back/fixtures/dilicom/in/DIF499492052/499492052.xml"),
        version="3.0",
    ).products[0]

    service = object.__new__(DilicomService)
    metadata = service._get_metadatas_from_onix(product)  # pylint: disable=W0212

    assert metadata["code_langue"] in {"FRE", "fre", "FR"}
    assert metadata["langue"] in {"français", "fre", "fr"}
    assert "sujets" not in metadata
    assert "sujet" not in metadata
    assert metadata["dimensions_mm"] == "210*140*5"
    assert metadata["poids_grammes"] == "110"
    assert metadata["ref_bnf"] == "FRBNF468557930000005"
    assert metadata["notice_bnf"] == "http://catalogue.bnf.fr/ark:/12148/cb46855793p"


def test_dilicom_extracts_bnf_metadata_when_present() -> None:
    """Les identifiants BNF doivent être remontés quand le fichier ONIX les fournit."""
    product = Notice.parse_full(
        Path("tests/back/fixtures/dilicom/in/DIF499492052/499492052.xml"),
        version="3.0",
    ).products[0]

    service = object.__new__(DilicomService)
    metadata = service._get_metadatas_from_onix(product)  # pylint: disable=W0212

    assert metadata["ref_bnf"] == "FRBNF468557930000005"
    assert metadata["notice_bnf"] == "http://catalogue.bnf.fr/ark:/12148/cb46855793p"


def test_get_values_from_onix_returns_sqlalchemy_object_price() -> None:
    """
    Le dictionnaire métier doit exposer un `ObjectPrices` complet pour la
    persistance du prix courant.
    """
    product = Notice.parse_full(
        Path("tests/back/fixtures/dilicom/in/DIF499492052/499492052.xml"),
        version="3.0",
    ).products[0]

    service = object.__new__(DilicomService)
    service.supplier_repo = type(   # type: ignore
        "S",
        (),
        {
            "get_by_gln13": lambda self,
            gln: type(
                "Supplier",
                (),
                {
                    "id": 1,
                    "name": "Supplier"
                }
            )()
        }
    )()
    service.objects_repo = type(    # type: ignore
        "O",
        (),
        {"get_current_vat_rates": lambda self: {5.5: 2}}
    )()
    service.refresh_vat_rate_cache = lambda: None
    service.vat_rates_by_value = {5.5: 2}

    values = service._get_values_from_onix(product)  # pylint: disable=W0212

    assert values is not None
    assert isinstance(values["object_price"], ObjectPrices)
    assert float(values["object_price"].price) == 7.58
    assert values["object_price"].vat_rate_id == 2


def test_dilicom_imports_two_vat_prices_for_single_product(
        db_session_main: Session,
        supplier,
    ) -> None:
    """Un produit ONIX avec deux taxes doit créer deux lignes de prix distinctes."""
    vat_5 = VatRate(
        code=1,
        rate=5.5,
        label="Taux réduit",
        date_start=datetime.now(timezone.utc),
    )
    vat_20 = VatRate(
        code=3,
        rate=20.0,
        label="Taux normal",
        date_start=datetime.now(timezone.utc),
    )
    db_session_main.add_all([vat_5, vat_20])
    db_session_main.flush()

    product = Notice.parse_full(Path("tests/fixtures/9782362563560.xml"), version="3.0").products[0]

    service = object.__new__(DilicomService)
    service.supplier_repo = type(   # type: ignore
        "S",
        (),
        {"get_by_gln13": lambda self, gln: supplier}
    )()
    service.objects_repo = ObjectsRepository(db_session_main)
    service.refresh_vat_rate_cache = lambda: None
    service.vat_rates_by_value = {5.5: vat_5.id, 20.0: vat_20.id}

    values = service._get_values_from_onix(product)  # pylint: disable=W0212
    assert values is not None
    assert len(values["object_prices"]) == 2
    assert {
        float(price.price) for price in values["object_prices"]
    } == {7.58, 7.42}
    assert {
        float(price.vat_rate_id or 0) for price in values["object_prices"]
    } == {vat_5.id, vat_20.id}

    existing = GeneralObjects(
        supplier_id=supplier.id,
        general_object_type="book",
        ean13=values["general_object"].ean13,
        name="Livre existant",
        description="Livre existant",
    )
    db_session_main.add(existing)
    db_session_main.flush()

    repo = ObjectsRepository(db_session_main)
    repo.save_or_update_from_object(
        general_object=values["general_object"],
        book=values["book"],
        obj_metadatas=values["obj_metadatas"],
        object_price=values["object_prices"],
    )

    stored = repo.get_by_ref(values["general_object"].ean13)
    assert stored is not None
    assert stored.id == existing.id
    assert stored.supplier_id == supplier.id
    assert len(stored.prices) == 2
    assert all(price.to_date is None for price in stored.prices)
    assert {float(price.price) for price in stored.prices} == {7.58, 7.42}
    assert {float(price.vat_rate.rate) for price in stored.prices} == {5.5, 20.0}


def test_dilicom_metadata_ignores_supporting_resources_but_keeps_bnf_and_language() -> None:
    """Les ressources d’image ONIX ne doivent pas produire des métadonnées d’objet."""
    product = Notice.parse_full(Path("tests/fixtures/499492052.xml"), version="3.0").products[0]

    service = object.__new__(DilicomService)
    metadata = service._get_metadatas_from_onix(product)  # pylint: disable=W0212

    assert metadata["code_langue"] in {"FRE", "FR", "fre", "fr"}
    assert metadata["langue"] in {"français", "fre", "fr"}
    assert metadata["dimensions_mm"] == "210*140*5"
    assert metadata["poids_grammes"] == "110"
    assert metadata["ref_bnf"] == "FRBNF468557930000005"
    assert metadata["notice_bnf"] == "http://catalogue.bnf.fr/ark:/12148/cb46855793p"
    assert not any("cover" in key.lower() or "image" in key.lower() for key in metadata)


def test_save_or_update_from_object_keeps_taxable_amount_and_vat_rate_id(
    db_session_main: Session,
    supplier,
) -> None:
    """Le prix courant doit conserver la base taxable HT et l'identifiant de TVA associé."""
    vat_5 = VatRate(
        code=1,
        rate=5.5,
        label="Taux réduit",
        date_start=datetime.now(timezone.utc),
    )
    db_session_main.add(vat_5)
    db_session_main.flush()

    repo = ObjectsRepository(db_session_main)
    obj = GeneralObjects(
        supplier_id=supplier.id,
        general_object_type="book",
        ean13="9780000000011",
        name="Livre HT/VAT",
        description="Vérification de la base taxable",
    )

    repo.save_or_update_from_object(
        obj,
        object_price=ObjectPrices(
            price=7.58,
            vat_rate_id=vat_5.id,
        ),
    )

    saved = repo.get_by_ref("9780000000011")
    assert saved is not None
    assert float(saved.get_price()) == 7.58
    assert saved._current_price_row().vat_rate_id == vat_5.id  # pylint: disable=protected-access # type: ignore


def test_dilicom_service_uses_cached_vat_rates(db_session_main: Session) -> None:
    """
    Le service doit charger les TVA actives au début du workflow pour éviter les requêtes répétées.
    """
    vat_5 = VatRate(
        code=1,
        rate=5.5,
        label="Taux réduit",
        date_start=datetime.now(timezone.utc),
    )
    vat_20 = VatRate(
        code=3,
        rate=20.0,
        label="Taux normal",
        date_start=datetime.now(timezone.utc),
    )
    db_session_main.add_all([vat_5, vat_20])
    db_session_main.flush()

    service = object.__new__(DilicomService)
    service.objects_repo = ObjectsRepository(db_session_main)
    service.refresh_vat_rate_cache()

    assert service.vat_rates_by_value[5.5] == vat_5.id
    assert service.vat_rates_by_value[20.0] == vat_20.id
    assert service._get_vat_rate_id("5.50") == vat_5.id  # pylint: disable=W0212


def test_update_status_handles_already_created_reference(
        db_session_main: Session,
        supplier
    ) -> None:
    """Un statut déjà final ne doit plus provoquer une erreur lors de la route de sync."""
    obj = GeneralObjects(
        supplier_id=supplier.id,
        general_object_type="book",
        ean13="9780000000010",
        name="Objet sync",
        description="Objet de test pour la synchronisation Dilicom",
    )
    db_session_main.add(obj)
    db_session_main.flush()

    ref = DilicomReferencial(
        ean13=obj.ean13,
        gln13=supplier.gln13,
        create_ref=True,
        delete_ref=False,
        dilicom_synced=True,
    )
    db_session_main.add(ref)
    db_session_main.flush()

    repo = DilicomReferencialRepository(db_session_main)
    updated = repo.update_status(obj.ean13)

    assert updated.dilicom_synced is True
    assert updated.ean13 == obj.ean13


def test_save_or_update_from_object_is_idempotent_on_same_ean(
    db_session_main: Session,
    supplier,
) -> None:
    """Le même EAN doit être mis à jour plutôt que réinséré plusieurs fois dans la même session."""
    repo = ObjectsRepository(db_session_main)
    first = GeneralObjects(
        supplier_id=supplier.id,
        general_object_type="book",
        ean13="9782081222199",
        name="Marlaguette",
        description="version initiale",
    )
    second = GeneralObjects(
        supplier_id=supplier.id,
        general_object_type="book",
        ean13="9782081222199",
        name="Marlaguette updated",
        description="version corrigée",
    )

    repo.save_or_update_from_object(
        first,
        object_price=ObjectPrices(price=9.95, vat_rate_id=None),
    )
    repo.save_or_update_from_object(
        second,
        object_price=ObjectPrices(price=12.50, vat_rate_id=None),
    )

    stored = repo.get_by_ref("9782081222199")
    assert stored is not None
    assert stored.name == "Marlaguette updated"
    assert stored.description == "version corrigée"
    assert db_session_main.execute(
        select(func.count())    #pylint: disable=E1102
        .select_from(GeneralObjects)
        .where(GeneralObjects.ean13 == "9782081222199")
    ).scalar_one() == 1


def test_price_history_closes_only_matching_vat_and_preserves_future_price(
) -> None:
    """Un nouveau prix clôture sa TVA courante sans supprimer le prix futur programmé."""
    today = date.today()
    future_date = today + timedelta(days=30)
    obj = GeneralObjects(
        supplier_id=1,
        general_object_type="book",
        ean13="9780000000012",
        name="Historique tarifaire",
        description="Prix Dilicom",
    )
    obj.prices.extend(
        [
            ObjectPrices(price=10.0, vat_rate_id=1, from_date=today - timedelta(days=30)),
            ObjectPrices(price=20.0, vat_rate_id=1, from_date=future_date),
            ObjectPrices(price=8.0, vat_rate_id=2, from_date=today - timedelta(days=30)),
        ]
    )

    repo = object.__new__(ObjectsRepository)
    repo._apply_price_rows(  # pylint: disable=protected-access
        obj,
        [ObjectPrices(price=15.0, vat_rate_id=1, from_date=today)],
    )

    prices_by_amount = {float(price.price): price for price in obj.prices}
    assert prices_by_amount[10.0].to_date == today - timedelta(days=1)
    assert prices_by_amount[15.0].to_date == future_date - timedelta(days=1)
    assert prices_by_amount[20.0].from_date == future_date
    assert prices_by_amount[20.0].to_date is None
    assert prices_by_amount[8.0].to_date is None
