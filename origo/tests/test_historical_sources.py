import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest import mock

import numpy
from django.core.cache import caches
from django.test import SimpleTestCase, override_settings

from origo.services import isof, ksamsok, kyrkor, lantmateriet_kartblad, lantmateriet_ortofoto, raa_lamningar, riksarkivet, runor, wikidata

LOCMEM = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "t-default"},
    "geodata": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "t-geodata"},
}


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self.ok = status_code < 400
        self.headers = {}
        self._payload = payload

    def json(self):
        return self._payload

    def close(self):
        pass


def _lit(value):
    return [{"type": "literal", "value": value}]


def _uri(value):
    return [{"type": "uri", "value": value}]


def _tora_place(place_id, name, northing, easting):
    subject = riksarkivet.TORA + place_id
    return {
        "metadata": {
            subject: {
                riksarkivet.RDF_TYPE: _uri(riksarkivet.TORA_SCHEMA + "HistoricalSettlementUnit"),
                riksarkivet.SKOS_PREF_LABEL: _lit(name),
                riksarkivet.TORA_SCHEMA + "sweref99_n": _lit(northing),
                riksarkivet.TORA_SCHEMA + "sweref99_e": _lit(easting),
            }
        }
    }


def _coordinate_source(place_id, image_id, title, year):
    return {
        "metadata": {
            "https://data.riksarkivet.se/tora/coordinatesource/1": {
                riksarkivet.RDF_TYPE: _uri(riksarkivet.TORA_SCHEMA + "CoordinateSource"),
                riksarkivet.DCTERMS + "references": _uri(riksarkivet.TORA + place_id),
                riksarkivet.DCTERMS + "source": _lit(image_id),
                riksarkivet.DCTERMS + "title": _lit(title),
                riksarkivet.DCTERMS + "date": _lit(year),
            }
        }
    }


def _solr(children):
    return FakeResponse(payload={"results": len(children), "resource": {"children": children}})


@override_settings(CACHES=LOCMEM)
class RiksarkivetTests(SimpleTestCase):
    # One 10 km cell around SWEREF N 6590000-6600000, E 600000-610000.
    BBOX = (16.83, 59.455, 16.85, 59.465)

    def setUp(self):
        caches["geodata"].clear()

    def test_places_in_bbox_filters_exactly_and_attaches_maps(self):
        def fake_get(url, params=None, **kwargs):
            query = params["query"]
            if "store/55" in query:
                return _solr([_coordinate_source("25792", "R0002568_00062", "C5b:46", "1685")])
            return _solr([
                _tora_place("25792", "Ekebytorp", "6592933,9276", "604367,0091"),
                # A prefix hit from another cell: must be dropped.
                _tora_place("1", "Annan cell", "6602000,0", "604000,0"),
                # In the cell, but east of the box: must be dropped.
                _tora_place("2", "Utanför", "6592900,0", "608000,0"),
            ])

        with mock.patch("requests.get", side_effect=fake_get):
            places = riksarkivet.places_in_bbox(self.BBOX)

        self.assertEqual([p["id"] for p in places], ["25792"])
        place = places[0]
        self.assertAlmostEqual(place["lon"], 16.8415, places=3)
        self.assertAlmostEqual(place["lat"], 59.4619, places=3)
        self.assertEqual(place["maps"][0]["image_id"], "R0002568_00062")
        self.assertEqual(place["maps"][0]["year"], 1685)

    def test_too_many_cells_is_refused(self):
        with self.assertRaises(riksarkivet.RiksarkivetTooLargeError):
            riksarkivet.places_in_bbox((14.0, 58.0, 18.0, 60.0))

    def test_sheet_with_locked_images(self):
        def fake_get(url, **kwargs):
            if url.endswith("info.json"):
                return FakeResponse(payload={"width": 8496, "height": 5670})
            return FakeResponse(status_code=401)

        with mock.patch("requests.get", side_effect=fake_get):
            sheet = riksarkivet.sheet("R0002568_00062")

        self.assertEqual((sheet["width"], sheet["height"], sheet["is_open"]), (8496, 5670, False))


@override_settings(CACHES=LOCMEM)
class KsamsokTests(SimpleTestCase):
    def setUp(self):
        caches["geodata"].clear()

    @staticmethod
    def _record(item_id, lon, lat):
        return {"field": [
            {"name": "itemId", "content": f"http://kulturarvsdata.se/raa/{item_id}"},
            {"name": "itemLabel", "content": "Helgarö kyrka"},
            {"name": "serviceName", "content": "bbrb"},
            {"name": "lon", "content": lon},
            {"name": "lat", "content": lat},
        ]}

    def test_tiles_are_merged_deduplicated_and_cut_to_the_box(self):
        # Every one of the 12 tiles answers with the same single-hit object
        # (K-samsök's JSON for one hit), plus one site outside the box.
        inside = self._record("bbr/21400000440968", 16.9, 59.4)
        outside = self._record("bbr/21400000000001", 16.71, 59.31)

        def fake_get(url, params=None, **kwargs):
            bbox = params["query"].split('"')[1].split()
            records = outside if bbox[0] == "16.7" and bbox[1] == "59.3" else inside
            return FakeResponse(payload={"result": {"totalHits": 1, "records": {"record": records}}})

        with mock.patch("requests.get", side_effect=fake_get) as get:
            sites = ksamsok.sites_in_bbox((16.75, 59.35, 17.0, 59.5))
            cached = ksamsok.sites_in_bbox((16.75, 59.35, 17.0, 59.5))

        self.assertEqual(get.call_count, 12)
        self.assertEqual([s["id"] for s in sites], ["bbr/21400000440968"])
        self.assertEqual(cached, sites)

    def test_a_church_and_its_own_remain_are_one_site(self):
        def item(item_id, kind, name, lon, lat):
            return {"id": item_id, "kind": kind, "name": name, "lon": lon, "lat": lat}

        # Alunda kyrka and its remain 6 m apart (live positions); a lost
        # church's remain 72 m from Allhelgonakyrkan in Lund stays a remain.
        alunda = item("bbr/21400000444523", "church", "Alunda kyrka", 18.068097, 60.060081)
        alunda_remain = item("lamning/8ba78462", "remain", "Kyrka/kapell", 18.068171, 60.060048)
        lund = item("bbr/1", "church", "Allhelgonakyrkan", 13.2, 55.7)
        lost = item("lamning/lost", "remain", "Kyrka/kapell", 13.2012, 55.7)
        grave = item("lamning/grave", "remain", "Gravfält", 18.06809, 60.06008)
        pairs = ksamsok._church_remains([alunda, alunda_remain, lund, lost, grave])
        self.assertEqual(pairs, {"bbr/21400000444523": alunda_remain})

    def test_a_remain_goes_to_the_nearer_of_two_churches_only(self):
        def item(item_id, kind, lon):
            return {"id": item_id, "kind": kind, "name": "Kyrka/kapell", "lon": lon, "lat": 59.9}

        # Uppsala-Näs: the remain lies 2 m from the small church, 22 m from the other.
        small = item("bbr/small", "church", 17.60004)
        large = item("bbr/large", "church", 17.6004)
        remain = item("lamning/a", "remain", 17.6)
        self.assertEqual(ksamsok._church_remains([large, small, remain]), {"bbr/small": remain})

    def test_texts_are_grouped_under_their_type_with_the_long_ones_first(self):
        # The shapes K-samsök's full record gives (verified live).
        record = {"@graph": [
            {"@type": "ksam:ItemDescription", "ksam:type": "Takform", "ksam:desc": "Sadeltak - Valmat"},
            {"@type": "ksam:ItemDescription", "ksam:type": {"@value": "Beskrivning", "@language": "sv"},
             "ksam:desc": {"@value": "Runsten, röd granit. \n\nUppmålad 1989.", "@language": "sv"}},
            {"@type": "ksam:ItemDescription", "ksam:type": "Ingående lämningar",
             "ksam:desc": "Hög, antal 1.Stensättning, antal 53."},
            {"@type": "ksam:ItemDescription", "ksam:type": "Takform", "ksam:desc": "Sadeltak - Valmat"},
        ]}
        self.assertEqual(ksamsok._sections(record), [
            {"type": "Beskrivning", "paragraphs": ["Runsten, röd granit.", "Uppmålad 1989."]},
            {"type": "Ingående lämningar", "paragraphs": ["Hög, antal 1", "Stensättning, antal 53."]},
            {"type": "Takform", "paragraphs": ["Sadeltak - Valmat"]},
        ])

    def test_a_building_protected_as_a_church_is_a_church(self):
        church = self._record("bbr/21400000444523", 18.068, 60.06)
        church["field"].append({"name": "itemSpecification", "content": "Kyrkligt kulturminne. 4 kap. KML"})
        house = self._record("bbr/21400000000002", 18.07, 60.061)
        house["field"].append({"name": "itemSpecification", "content": "Byggnadsminne. 3 kap. KML"})
        payload = {"result": {"totalHits": 2, "records": {"record": [church, house]}}}
        with mock.patch("requests.get", return_value=FakeResponse(payload=payload)) as get:
            sites = ksamsok.sites_in_bbox((18.05, 60.05, 18.09, 60.07))

        self.assertIn("itemSpecification", get.call_args.kwargs["params"]["fields"])
        self.assertEqual({s["id"]: s["kind"] for s in sites},
                         {"bbr/21400000444523": "church", "bbr/21400000000002": "building"})

    def test_too_many_hits_in_a_tile_is_refused(self):
        payload = {"result": {"totalHits": 999_999, "records": {"record": []}}}
        with mock.patch("requests.get", return_value=FakeResponse(payload=payload)):
            with self.assertRaises(ksamsok.KsamsokTooLargeError):
                ksamsok.sites_in_bbox((16.81, 59.41, 16.82, 59.42))

    def test_too_many_tiles_is_refused_without_a_request(self):
        with mock.patch("requests.get") as get:
            with self.assertRaises(ksamsok.KsamsokTooLargeError):
                ksamsok.sites_in_bbox((10.0, 55.0, 24.0, 69.0))
        get.assert_not_called()


@override_settings(CACHES=LOCMEM)
class ParishPhotoTests(SimpleTestCase):
    def setUp(self):
        caches["geodata"].clear()

    @staticmethod
    def _answer(records, total=None):
        total = len(records) if total is None else total
        return FakeResponse(payload={"result": {"totalHits": total, "records": {"record": records}}})

    @staticmethod
    def _remain(parish, lon, lat):
        return {"field": [
            {"name": "parishName", "content": parish},
            {"name": "countyName", "content": "Uppsala"},
            {"name": "lon", "content": lon},
            {"name": "lat", "content": lat},
        ]}

    @staticmethod
    def _photo(key, thumbnail, *, title=None, time=None, byline=None, highres=None, html=True, tags=()):
        """One full ("presentation") record as K-samsök writes it."""
        uuid = f"0000{key}"
        parts = [f"<pres:entityUri>http://kulturarvsdata.se/raa/dokumentation/{uuid}</pres:entityUri>"]
        if time:
            parts.append(f"<pres:context><pres:timeLabel>{time}</pres:timeLabel></pres:context>")
        image = [f'<pres:src type="thumbnail">{thumbnail}</pres:src>']
        if highres:
            image.append(f'<pres:src type="highres">{highres}</pres:src>')
        if byline:
            image.append(f"<pres:byline>{byline}</pres:byline>")
        parts.append(f"<pres:image>{''.join(image)}</pres:image>")
        if title:
            parts.append(f"<pres:itemLabel>{title}</pres:itemLabel>")
        if html:
            parts.append(
                '<pres:representations><pres:representation format="HTML">'
                f"http://kulturarvsdata.se/raa/dokumentation/html/{uuid}"
                "</pres:representation></pres:representations>"
            )
        parts.extend(f"<pres:tag>{tag}</pres:tag>" for tag in tags)
        return f'<record><pres:item xmlns:pres="http://kulturarvsdata.se/presentation#">{"".join(parts)}</pres:item></record>'

    @staticmethod
    def _photos(records, total=None):
        total = len(records) if total is None else total
        response = FakeResponse()
        response.content = (
            f'<?xml version="1.0" encoding="UTF-8"?><result><totalHits>{total}</totalHits>'
            f"<records>{''.join(records)}</records></result>"
        ).encode("utf-8")
        return response

    def test_nearest_remain_names_the_parish_and_photos_are_read(self):
        near = self._remain("Alunda", 18.085, 60.065)
        far = self._remain("Morkarla", 18.07, 60.08)
        photos = [
            self._photo(
                "a",
                "https://pub.raa.se/a/miniatyr",
                title="Alunda kyrka",
                time="1961-01-01 00:00:00 - 1961-12-31 00:00:00",
                byline="Nordström, Alf",
                highres="https://pub.raa.se/a",
                tags=("Exteriörer", "Kyrkor", "Byggnadsverk"),
            ),
            # No large image: the thumbnail stands in; no HTML page: the id links.
            self._photo("b", "https://pub.raa.se/b/miniatyr", html=False, tags=("Kyrkor",)),
            # An http image would be blocked as mixed content.
            self._photo("c", "http://example.se/c.jpg", tags=("Kyrkor",)),
            self._photo("d", "https://pub.raa.se/d/miniatyr", tags=("Flygbilder",)),
        ]
        answers = [self._answer([]), self._answer([far, near]), self._photos(photos)]

        with mock.patch("requests.get", side_effect=answers) as get:
            result = ksamsok.parish_photos(18.08, 60.06, 1)
            churches = ksamsok.parish_photos(18.08, 60.06, 1, "Kyrkor")

        self.assertEqual(get.call_count, 3)
        # The first box is empty, so the second, wider one is searched.
        widths = [
            round(float(box[2]) - float(box[0]), 5)
            for box in (call.kwargs["params"]["query"].split('"')[1].split() for call in get.call_args_list[:2])
        ]
        self.assertEqual(widths, [2 * ksamsok.PARISH_SEARCH_DEGREES[0], 2 * ksamsok.PARISH_SEARCH_DEGREES[1]])
        photo_query = get.call_args_list[2].kwargs["params"]
        self.assertIn('parishName="Alunda" AND countyName="Uppsala"', photo_query["query"])
        self.assertEqual(photo_query["recordSchema"], "presentation")
        self.assertEqual(photo_query["hitsPerPage"], ksamsok.PHOTO_FETCH_PAGE)
        self.assertEqual((result["parish"], result["county"], result["total"]), ("Alunda", "Uppsala", 3))
        # The source's order is kept.
        self.assertEqual(
            [p["id"] for p in result["photos"]],
            ["raa/dokumentation/0000a", "raa/dokumentation/0000b", "raa/dokumentation/0000d"],
        )
        church, plain, _aerial = result["photos"]
        self.assertEqual(
            (church["title"], church["year"], church["photographer"], church["image"], church["url"]),
            (
                "Alunda kyrka",
                1961,
                "Nordström, Alf",
                "https://pub.raa.se/a",
                "http://kulturarvsdata.se/raa/dokumentation/html/0000a",
            ),
        )
        self.assertEqual(
            (plain["year"], plain["image"], plain["url"]),
            (None, "https://pub.raa.se/b/miniatyr", "http://kulturarvsdata.se/raa/dokumentation/0000b"),
        )
        # The dropped http photo's word is not counted; most used first.
        self.assertEqual(
            result["tags"],
            [
                {"name": "Kyrkor", "count": 2},
                {"name": "Byggnadsverk", "count": 1},
                {"name": "Exteriörer", "count": 1},
                {"name": "Flygbilder", "count": 1},
            ],
        )
        # One word: from the cached parish, without another request.
        self.assertEqual((churches["tag"], churches["total"]), ("Kyrkor", 2))
        self.assertEqual([p["id"] for p in churches["photos"]], [church["id"], plain["id"]])
        self.assertEqual(churches["tags"], result["tags"])

    def test_no_remain_nearby_gives_an_empty_answer_without_a_photo_search(self):
        with mock.patch("requests.get", return_value=self._answer([])) as get:
            result = ksamsok.parish_photos(19.5, 57.0, 1)

        self.assertEqual(get.call_count, len(ksamsok.PARISH_SEARCH_DEGREES))
        self.assertEqual((result["parish"], result["total"], result["photos"]), (None, 0, []))

    def test_a_large_parish_is_fetched_whole_across_source_pages(self):
        near = self._remain("Falun", 15.635, 60.615)

        def photo(index):
            return self._photo(f"{index:04d}", f"https://pub.raa.se/{index}/miniatyr")

        size = ksamsok.PHOTO_FETCH_PAGE
        pages = [
            self._photos([photo(i) for i in range(0, size)], total=size + 10),
            self._photos([photo(i) for i in range(size, size + 10)], total=size + 10),
        ]
        with mock.patch("requests.get", side_effect=[self._answer([near]), *pages]) as get:
            first = ksamsok.parish_photos(15.63, 60.61, 1)
            last_page = (size + 10 - 1) // ksamsok.PHOTOS_PER_PAGE + 1
            last = ksamsok.parish_photos(15.63, 60.61, last_page)

        self.assertEqual(get.call_count, 3)
        self.assertEqual(get.call_args_list[2].kwargs["params"]["startRecord"], size + 1)
        self.assertEqual(first["total"], size + 10)
        self.assertEqual(first["photos"][0]["id"], "raa/dokumentation/00000000")
        self.assertEqual(last["photos"][-1]["id"], f"raa/dokumentation/0000{size + 9:04d}")

    def test_quick_answers_the_first_page_alone_until_the_parish_is_cached(self):
        near = self._remain("Alunda", 18.085, 60.065)
        first_page = self._photos(
            [self._photo("a", "https://pub.raa.se/a/miniatyr", tags=("Kyrkor",))], total=104
        )
        whole = self._photos([self._photo("a", "https://pub.raa.se/a/miniatyr", tags=("Kyrkor",))])

        with mock.patch("requests.get", side_effect=[self._answer([near]), first_page, whole]) as get:
            quick = ksamsok.parish_photos(18.08, 60.06, 1, quick=True)
            full = ksamsok.parish_photos(18.08, 60.06, 1)
            quick_again = ksamsok.parish_photos(18.08, 60.06, 1, quick=True)

        self.assertEqual(get.call_count, 3)
        self.assertEqual(get.call_args_list[1].kwargs["params"]["hitsPerPage"], ksamsok.PHOTOS_PER_PAGE)
        self.assertEqual((quick["complete"], quick["total"], quick["tags"]), (False, 104, []))
        self.assertEqual([p["id"] for p in quick["photos"]], ["raa/dokumentation/0000a"])
        self.assertEqual((full["complete"], full["tags"]), (True, [{"name": "Kyrkor", "count": 1}]))
        # Once the parish is cached, quick answers from it in full.
        self.assertEqual(quick_again, full)

    def test_page_out_of_range_is_refused_without_a_request(self):
        with mock.patch("requests.get") as get:
            with self.assertRaises(ValueError):
                ksamsok.parish_photos(18.08, 60.06, ksamsok.MAX_PHOTO_PAGE + 1)
        get.assert_not_called()


ORTHOPHOTO = {
    "BASE_URL": "https://maps.lantmateriet.se/historiska-ortofoton/wms/v1",
    "USERNAME": "user",
    "PASSWORD": "secret",
}


@override_settings(CACHES=LOCMEM, LANTMATERIET_HISTORICAL_ORTHOPHOTO=ORTHOPHOTO)
class OrthophotoTileTests(SimpleTestCase):
    def setUp(self):
        caches["geodata"].clear()

    @staticmethod
    def _image(content_type="image/jpeg", body=b"\xff\xd8\xff tile"):
        response = FakeResponse()
        response.headers = {"Content-Type": content_type}
        response.content = body
        return response

    def test_tile_asks_the_wms_for_the_tile_in_web_mercator_and_is_cached(self):
        with mock.patch("requests.get", return_value=self._image()) as get:
            first = lantmateriet_ortofoto.tile("1975", 15, 18029, 9505)
            second = lantmateriet_ortofoto.tile("1975", 15, 18029, 9505)

        self.assertEqual(first, b"\xff\xd8\xff tile")
        self.assertEqual(second, first)
        get.assert_called_once()
        params = get.call_args.kwargs["params"]
        self.assertEqual(
            (params["layers"], params["crs"], params["width"], params["height"]),
            ("OI.Histortho_75", "EPSG:3857", 512, 512),
        )
        west, south, east, north = (float(value) for value in params["bbox"].split(","))
        size = 2 * lantmateriet_ortofoto.HALF_WORLD / 2**15
        self.assertAlmostEqual(east - west, size)
        self.assertAlmostEqual(north - south, size)
        self.assertAlmostEqual(west, -lantmateriet_ortofoto.HALF_WORLD + 18029 * size)
        self.assertTrue(get.call_args.kwargs["headers"]["Authorization"].startswith("Basic "))

    def test_unknown_layer_low_zoom_and_tiles_outside_sweden_make_no_request(self):
        with mock.patch("requests.get") as get:
            self.assertIsNone(lantmateriet_ortofoto.tile("1980", 15, 18029, 9505))
            self.assertIsNone(lantmateriet_ortofoto.tile("2001-farg", 15, 18029, 9505))
            self.assertIsNone(lantmateriet_ortofoto.tile("1960", 10, 563, 297))
            self.assertIsNone(lantmateriet_ortofoto.tile("1960", 18, 144232, 76040))
            self.assertIsNone(lantmateriet_ortofoto.tile("1960", 15, 16597, 11273))  # Paris
        get.assert_not_called()

    def test_colour_and_infrared_layers_ask_for_their_own_wms_layer(self):
        with mock.patch("requests.get", return_value=self._image()) as get:
            lantmateriet_ortofoto.tile("2003-farg", 15, 18029, 9505)
            lantmateriet_ortofoto.tile("2004-ir", 15, 18029, 9505)
            lantmateriet_ortofoto.tile("1995", 15, 18029, 9505)
        self.assertEqual(
            [call.kwargs["params"]["layers"] for call in get.call_args_list],
            ["OI.Histortho_color_2003", "OI.Histortho_ir_2004", "OI.Histortho_bw_1995"],
        )

    def test_layers_at_keeps_the_layers_whose_overview_tile_has_photo(self):
        photo = {"OI.Histortho_60", "OI.Histortho_75", "OI.Histortho_bw_2000"}

        def answer(url, params, **kwargs):
            body = b"\xff\xd8\xff" + (b"x" * 60_000 if params["layers"] in photo else b"")
            return self._image(body=body)

        with mock.patch("requests.get", side_effect=answer) as get:
            self.assertEqual(lantmateriet_ortofoto.layers_at(18.08, 60.06), ["1960", "1975", "2000"])
            self.assertEqual(get.call_count, len(lantmateriet_ortofoto.LAYERS))
            # Cached: asking again sends nothing.
            lantmateriet_ortofoto.layers_at(18.08, 60.06)
            self.assertEqual(get.call_count, len(lantmateriet_ortofoto.LAYERS))
        self.assertTrue(all(call.kwargs["params"]["width"] == 512 for call in get.call_args_list))

    def test_layers_at_outside_sweden_is_empty_without_a_request(self):
        with mock.patch("requests.get") as get:
            self.assertEqual(lantmateriet_ortofoto.layers_at(2.35, 48.86), [])
        get.assert_not_called()

    def test_a_wms_error_answered_as_xml_is_an_error_and_not_cached(self):
        error = self._image("application/vnd.ogc.se_xml", b"<ServiceExceptionReport/>")
        with mock.patch("requests.get", side_effect=[error, self._image()]):
            with self.assertRaises(lantmateriet_ortofoto.OrthophotoAPIError):
                lantmateriet_ortofoto.tile("1960", 15, 18029, 9505)
            self.assertEqual(lantmateriet_ortofoto.tile("1960", 15, 18029, 9505), b"\xff\xd8\xff tile")


RAA = {"URL": "https://pub.raa.se/visning/lamningar_v1/wms"}
UUID = "7954c08c-0000-4000-8000-000000000001"


@override_settings(CACHES=LOCMEM, RAA_LAMNINGAR=RAA)
class RaaRemainTests(SimpleTestCase):
    def setUp(self):
        caches["geodata"].clear()

    @staticmethod
    def _features(*features):
        return FakeResponse(payload={"type": "FeatureCollection", "features": list(features)})

    @staticmethod
    def _feature(uuid, raa_nummer):
        return {
            "properties": {
                "id": uuid,
                "raa_nummer": raa_nummer,
                "lamningsnummer": "L1941:3039",
                "lamningstyp": "Fyndplats",
                "antikvarisk_bedomning": "Övrig kulturhistorisk lämning",
                "aktualitetsstatus": "Bekräftad i fält",
                "faltdatum": None,
            }
        }

    def test_the_remain_with_the_same_id_is_chosen_and_cached(self):
        answer = self._features(self._feature("other", "Uppsala 586:1"), self._feature(UUID, "Uppsala 670"))
        with mock.patch("requests.get", return_value=answer) as get:
            first = raa_lamningar.remain_facts(UUID, 17.63, 59.897)
            second = raa_lamningar.remain_facts(UUID, 17.63, 59.897)

        self.assertEqual(first["raa_number"], "Uppsala 670")
        self.assertEqual(first["assessment"], "Övrig kulturhistorisk lämning")
        self.assertIsNone(first["field_date"])
        self.assertEqual(second, first)
        get.assert_called_once()
        params = get.call_args.kwargs["params"]
        self.assertEqual((params["request"], params["info_format"]), ("GetFeatureInfo", "application/json"))
        self.assertEqual((params["i"], params["j"]), (params["width"] // 2, params["height"] // 2))

    def test_no_remain_with_that_id_is_none(self):
        with mock.patch("requests.get", return_value=self._features(self._feature("other", "X 1:1"))):
            self.assertIsNone(raa_lamningar.remain_facts(UUID, 17.63, 59.897))

    def test_an_unreadable_answer_is_an_error(self):
        broken = FakeResponse()
        broken.json = mock.Mock(side_effect=ValueError)
        with mock.patch("requests.get", return_value=broken):
            with self.assertRaises(raa_lamningar.RaaAPIError):
                raa_lamningar.remain_facts(UUID, 17.63, 59.897)


@override_settings(CACHES=LOCMEM, SVENSKAKYRKAN_TOKEN="token")
class ChurchTests(SimpleTestCase):
    def setUp(self):
        caches["geodata"].clear()
        caches["default"].clear()

    @staticmethod
    def _building(raa_id, name, **facts):
        return {"id": 1, "namn": name, "identitetRAA": raa_id, **facts}

    def test_the_church_with_the_same_raa_number_is_chosen_and_only_named_facts_kept(self):
        same_name = self._building(21400000000001, "Dalby kyrka", nybyggnadFran=1100)
        ours = self._building(21400000444523, "Dalby kyrka", nybyggnadFran=1780, invigning=1787,
                              materialFasad="Puts", nybyggnadTill=None, teleslinga="Teleslinga finns")
        with mock.patch("requests.get", return_value=FakeResponse(payload=[same_name, ours])) as get:
            church = kyrkor.church_facts("21400000444523", "Dalby kyrka", 18.068, 60.06)
            kyrkor.church_facts("21400000444523", "Dalby kyrka", 18.068, 60.06)

        get.assert_called_once()
        params = get.call_args.kwargs["params"]
        self.assertEqual((params["namn"], params["kyrka"]), ("Dalby kyrka", "true"))
        self.assertEqual(church, {"built_from": 1780, "consecrated": 1787, "facade": "Puts"})

    def test_without_the_number_the_church_of_that_name_at_the_place_is_taken(self):
        # Morkarla kyrka: K-samsök bbrb/21420000040601, KBR identitetRAA 21400000444534.
        far = self._building(1, "Morkarla kyrka", xKoordinat=500000, yKoordinat=6600000, nybyggnadFran=1100)
        here = self._building(21400000444534, "Morkarla kyrka", xKoordinat=670780, yKoordinat=6662066,
                              nybyggnadFran=1400)
        with mock.patch("requests.get", return_value=FakeResponse(payload=[far, here])):
            church = kyrkor.church_facts("21420000040601", "Morkarla kyrka", 18.068097, 60.060081)
        self.assertEqual(church, {"built_from": 1400})

    def test_no_church_with_that_number_or_near_is_none(self):
        far = self._building(1, "Dalby kyrka", xKoordinat=500000, yKoordinat=6600000)
        with mock.patch("requests.get", return_value=FakeResponse(payload=[far])):
            self.assertIsNone(kyrkor.church_facts("21400000444523", "Dalby kyrka", 18.068, 60.06))

    def test_a_number_that_is_not_digits_or_a_missing_name_makes_no_request(self):
        with mock.patch("requests.get") as get:
            self.assertIsNone(kyrkor.church_facts("../byggnader", "Alunda kyrka", 18.068, 60.06))
            self.assertIsNone(kyrkor.church_facts("21400000444523", None, 18.068, 60.06))
        get.assert_not_called()


class FakeFtp:
    def __init__(self, listing):
        self.listing = listing

    def nlst(self, directory):
        return [f"{directory}/{name}" for name in self.listing[directory]]


class HistoricalSheetIndexTests(SimpleTestCase):
    def test_every_edition_of_an_ekonomisk_sheet_is_kept_and_placed_by_its_name(self):
        ftp = FakeFtp({
            "/Ekonomiska_kartan": ["7f"],
            "/Ekonomiska_kartan/7f": [
                "133_7f1c50_0_b2.tif", "133_7f1c50_0_b2.tfw", "133_7f1c75_0_b2.tif",
                "133_7f1c44-2_0_b2.tif", "133_7f1c44_0_b2.tif", "133_7f2d60_0.tiff",
            ],
        })
        editions = sorted(lantmateriet_kartblad._ekonomiska_sheets(ftp), key=lambda e: e["order"])

        self.assertEqual(
            [(e["id"], e["sheet"], e["years"]) for e in editions],
            [("7f1c-1944", "7f1c", "1944"), ("7f1c-1944-2", "7f1c", "1944"), ("7f1c-1950", "7f1c", "1950"), ("7f1c-1975", "7f1c", "1975")],
        )
        self.assertEqual(editions[0]["path"], "/Ekonomiska_kartan/7f/133_7f1c44_0_b2.tif")
        # Its .tfw (verified live): west edge E 1 460 000, north edge N 6 410 000 in RT90.
        from rasterio.warp import transform_bounds

        expected = transform_bounds("EPSG:3021", "EPSG:4326", 1_460_000, 6_405_000, 1_465_000, 6_410_000)
        for got, want in zip(editions[0]["bbox"], expected):
            self.assertAlmostEqual(got, want, places=5)

    def test_a_sheet_shows_its_newest_edition_not_after_the_year_else_its_oldest(self):
        editions = [
            {"id": "a-1944", "sheet": "a", "order": [1944, 0]},
            {"id": "a-1950", "sheet": "a", "order": [1950, 0]},
            {"id": "a-1975", "sheet": "a", "order": [1975, 0]},
            {"id": "b-1960", "sheet": "b", "order": [1960, 0]},
        ]
        chosen = lambda year: sorted(e["id"] for e in lantmateriet_kartblad._chosen(editions, year))
        self.assertEqual(chosen(None), ["a-1944", "b-1960"])
        self.assertEqual(chosen(1955), ["a-1950", "b-1960"])
        self.assertEqual(chosen(1980), ["a-1975", "b-1960"])

    def test_corners_of_a_rotated_sheet_come_in_map_order(self):
        # Sheet J112-61-20 as the index stores it.
        ring = [(317073, 6546875), (328963, 6546533), (328705, 6537616), (316815, 6537957), (317073, 6546875)]
        self.assertEqual(
            lantmateriet_kartblad._corners(ring),
            [(317073, 6546875), (328963, 6546533), (328705, 6537616), (316815, 6537957)],
        )

    def test_a_harad_scan_is_placed_on_its_corners(self):
        sheet = {"id": "J112-61-20", "corners": [[317073, 6546875], [328963, 6546533], [328705, 6537616], [316815, 6537957]]}
        source = mock.Mock(width=5940, height=4455)
        crs, transform, window, frame = lantmateriet_kartblad._placement(source, lantmateriet_kartblad.HARAD, sheet)
        self.assertEqual((window.width, window.height, frame), (5940, 4455, None))

        self.assertEqual(crs.to_epsg(), 3006)
        for (col, row), (x, y) in zip([(0, 0), (5940, 0), (5940, 4455), (0, 4455)], sheet["corners"]):
            east, north = transform * (col, row)
            self.assertAlmostEqual(east, x, delta=2)
            self.assertAlmostEqual(north, y, delta=2)


class GeneralstabFrameTests(SimpleTestCase):
    @staticmethod
    def _profile(paper=210):
        # From the scan's edge inward, shaped as measured on J243-92-1 and
        # J242-46-1: paper, the thick frame, the first thin line, a faint
        # speck of the paper, the second thin line, then map.
        import numpy

        profile = numpy.full(400, float(paper))
        profile[100:107] = 55
        profile[170] = 145
        profile[176] = 185
        profile[184] = 140
        profile[186:] = 175
        return profile

    def test_the_second_thin_line_is_found_past_a_speck_and_by_the_map(self):
        self.assertEqual(lantmateriet_kartblad._frame_side([self._profile(), self._profile(paper=195)]), [184.0, 184.0])

    def test_a_sample_without_the_thick_frame_has_no_line(self):
        import numpy

        self.assertEqual(lantmateriet_kartblad._frame_side([numpy.full(400, 170.0)]), [None])

    def test_a_side_is_fitted_straight_without_a_stray_sample(self):
        along = [float(a) for a in range(0, 1000, 100)]
        position = [500 + a * 0.02 for a in along]
        position[4] = 530  # a sample caught on something else
        slope, offset = lantmateriet_kartblad._fit_side(along, position, "J243-92-1")
        self.assertAlmostEqual(slope, 0.02, places=4)
        self.assertAlmostEqual(offset, 500, places=1)

    def test_a_frame_seen_in_too_few_samples_is_refused(self):
        with self.assertRaises(lantmateriet_kartblad.SheetError):
            lantmateriet_kartblad._fit_side([0.0, 100.0, 200.0], [500.0, None, None], "J242-46-1")


def _archive_document(raki, **fields):
    return {"RAKI": raki, **fields}


class ArchiveEditionTests(SimpleTestCase):
    BORGHOLM = [[560822.0, 6343595.8], [620191.4, 6341804.9], [618819.7, 6297314.2], [559475.6, 6299107.1]]

    def _index(self):
        return {
            lantmateriet_kartblad.EKONOMISKA: [{"id": "4g5i-1942", "sheet": "4g5i", "order": [1942, 0]}],
            lantmateriet_kartblad.GENERALSTAB: [
                {"id": "J243-22-1", "sheet": "J243-22", "corners": self.BORGHOLM, "bbox": [16.0, 56.8, 17.0, 57.2]}
            ],
        }

    def test_editions_the_ftp_server_lacks_are_added_on_its_sheets(self):
        answers = {
            "J133-4Gx*": [
                _archive_document("J133-4G5i42", TRAR="1942"),  # on the FTP server
                _archive_document("J133-4G5i42-1", TRAR="1942"),
                _archive_document("J133-4G5i77", TRAR="1977"),
                _archive_document("J133-4G5i77-extra"),  # no sheet's id
            ],
            "J243-*": [
                _archive_document("J243-22-1", TRAR="1874"),  # on the FTP server
                _archive_document("J243-22-6", TRAR="1933"),
                _archive_document("J243-22-8", DAAR="1953"),  # no print year
                _archive_document("J243-22-9"),  # no year at all
                _archive_document("J243-23-4", TRAR="1930"),  # a sheet the FTP server lacks
            ],
        }
        with mock.patch.object(lantmateriet_kartblad, "_archive"), mock.patch.object(
            lantmateriet_kartblad, "_archive_search", side_effect=lambda session, series, pattern: answers[pattern]
        ):
            found = lantmateriet_kartblad._archive_editions(self._index())

        ekonomiska = found[lantmateriet_kartblad.EKONOMISKA]
        self.assertEqual(
            [(e["id"], e["sheet"], e["document"], e["order"]) for e in ekonomiska],
            [("4g5i-1942-1", "4g5i", "J133-4G5i42-1", [1942, 1]), ("4g5i-1977", "4g5i", "J133-4G5i77", [1977, 0])],
        )
        # Torslunda 4G5i: E 1 540 000-1 545 000, N 6 275 000-6 280 000 in RT90.
        self.assertEqual(ekonomiska[1]["crs"], 3021)
        self.assertEqual(ekonomiska[1]["corners"], [[1_540_000, 6_280_000], [1_545_000, 6_280_000], [1_545_000, 6_275_000], [1_540_000, 6_275_000]])
        self.assertEqual(ekonomiska[1]["source"], "archive")

        generalstab = found[lantmateriet_kartblad.GENERALSTAB]
        self.assertEqual(
            [(e["id"], e["sheet"], e["years"], e["order"]) for e in generalstab],
            [("J243-22-6", "J243-22", "1933", [1933, 6]), ("J243-22-8", "J243-22", "1953", [1953, 8])],
        )
        self.assertEqual(generalstab[0]["corners"], self.BORGHOLM)
        self.assertEqual(generalstab[0]["crs"], 3006)

    def test_a_block_with_more_documents_than_an_answer_holds_is_asked_by_rows(self):
        asked = []

        def search(session, series, pattern):
            asked.append(pattern)
            if pattern == "J133-4Gx*":
                return None
            return [_archive_document(f"J133-4G{pattern[7]}a50")]

        with mock.patch.object(lantmateriet_kartblad, "_archive_search", side_effect=search):
            documents = lantmateriet_kartblad._archive_documents(None, lantmateriet_kartblad.EKONOMISKA, "J133-4G")

        self.assertEqual(asked, ["J133-4Gx*"] + [f"J133-4G{digit}x*" for digit in "0123456789"])
        self.assertEqual(len(documents), 10)


def _scan(width, height, frame, outer=None, seed=1):
    """A synthetic archive scan: paper, an outer frame line, the map's
    frame line and dense map inside it, labels in the margin."""
    rng = numpy.random.default_rng(seed)
    scan = numpy.empty((3, height, width), dtype="uint8")
    scan[0], scan[1], scan[2] = 240, 225, 180
    left, top, right, bottom = frame
    # Dense drawing on the paper: ink in 60 % of the pixels.
    drawn = rng.random((bottom - top, right - left)) < 0.6
    map_area = scan[:, top:bottom, left:right]
    map_area[:, drawn] = rng.integers(60, 160, size=(3, int(drawn.sum())), dtype="uint8")
    for l, t, r, b in [box for box in (outer, (left - 3, top - 3, right + 3, bottom + 3)) if box]:
        scan[:, t : t + 3, l:r] = 20
        scan[:, b - 3 : b, l:r] = 20
        scan[:, t:b, l : l + 3] = 20
        scan[:, t:b, r - 3 : r] = 20
    # Labels in the margin, between the two frames.
    for x in range(left + 40, right - 40, 90):
        scan[:, top - 30 : top - 22, x : x + 30] = 50
    return scan


def _dataset(scan):
    from rasterio.io import MemoryFile

    memory = MemoryFile()
    dataset = memory.open(driver="GTiff", width=scan.shape[2], height=scan.shape[1], count=3, dtype="uint8")
    dataset.write(scan)
    return memory, dataset


class ArchiveFrameTests(SimpleTestCase):
    def test_the_map_is_found_inside_its_line_not_at_the_outer_frame(self):
        frame = (303, 253, 1700, 1350)
        memory, source = _dataset(_scan(2000, 1600, frame, outer=(240, 190, 1763, 1413)))
        with memory, source:
            corners = lantmateriet_kartblad._archive_frame(source, (1700 - 303) / (1350 - 253), "test")
        for (col, row), want in zip(corners, [(303, 253), (1700, 253), (1700, 1350), (303, 1350)]):
            self.assertAlmostEqual(col, want[0], delta=2)
            self.assertAlmostEqual(row, want[1], delta=2)

    def test_a_frame_of_another_shape_than_the_sheet_is_refused(self):
        memory, source = _dataset(_scan(2000, 1600, (303, 253, 1700, 1350)))
        with memory, source, self.assertRaises(lantmateriet_kartblad.SheetError):
            lantmateriet_kartblad._archive_frame(source, 1.0, "test")

    def test_an_archive_edition_is_placed_by_its_frame_on_the_sheets_corners(self):
        corners = [[1_540_000, 6_280_000], [1_545_000, 6_280_000], [1_545_000, 6_275_000], [1_540_000, 6_275_000]]
        sheet = {"id": "4g5i-1977", "source": "archive", "crs": 3021, "corners": corners}
        memory, source = _dataset(_scan(1800, 1800, (300, 250, 1500, 1450)))
        with memory, source:
            crs, transform, window, frame = lantmateriet_kartblad._placement(source, lantmateriet_kartblad.EKONOMISKA, sheet)
        self.assertEqual(crs.to_epsg(), 3021)
        for (col, row), (x, y) in zip(frame, corners):
            east, north = transform * (col, row)
            self.assertAlmostEqual(east, x, delta=1)
            self.assertAlmostEqual(north, y, delta=1)


@override_settings(CACHES=LOCMEM, LANTMATERIET_HISTORICAL_SHEETS={"FTP_HOST": "ftp", "ROOT": "unused"})
class ArchiveScanTests(SimpleTestCase):
    EDITION = {"id": "J243-22-2", "document": "J243-22-2"}

    def setUp(self):
        caches["geodata"].clear()
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        pause = mock.patch.object(lantmateriet_kartblad, "ARCHIVE_PAUSE", 0)
        pause.start()
        self.addCleanup(pause.stop)

    @staticmethod
    def _pdf(width, height):
        from rasterio.io import MemoryFile

        with MemoryFile() as memory:
            with memory.open(driver="JPEG", width=width, height=height, count=3, dtype="uint8") as jpeg:
                jpeg.write(numpy.full((3, height, width), 200, dtype="uint8"))
            image = memory.read()
        return b"%PDF-1.4\n1 0 obj <</Filter /DCTDecode>> stream\n" + image + b"\nendstream\nendobj\n%%EOF"

    def _fetch(self, response):
        session = mock.Mock()
        session.get.return_value = response
        with mock.patch.object(lantmateriet_kartblad, "_archive", return_value=session):
            lantmateriet_kartblad._archive_scan(self.EDITION, self.folder / "scan.jpg")

    def test_the_logo_sent_for_a_missing_scan_is_not_a_scan(self):
        response = mock.Mock(content=self._pdf(825, 128))
        with self.assertRaises(lantmateriet_kartblad.SheetError) as raised:
            self._fetch(response)
        self.assertNotIsInstance(raised.exception, lantmateriet_kartblad.SheetFetchError)

    def test_the_jpeg_is_taken_out_of_the_pdf(self):
        self._fetch(mock.Mock(content=self._pdf(2400, 2100)))
        import rasterio

        with rasterio.open(self.folder / "scan.jpg") as scan:
            self.assertEqual((scan.width, scan.height, scan.count), (2400, 2100, 3))
        self.assertIsNone(caches["geodata"].get(lantmateriet_kartblad.ARCHIVE_TURN_KEY))

    def test_a_server_error_is_tried_again_later(self):
        import requests

        response = mock.Mock()
        response.raise_for_status.side_effect = requests.HTTPError(response=mock.Mock(status_code=503))
        with self.assertRaises(lantmateriet_kartblad.SheetFetchError):
            self._fetch(response)


@override_settings(CACHES=LOCMEM)
class HistoricalSheetStatusTests(SimpleTestCase):
    def setUp(self):
        caches["geodata"].clear()
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.settings = override_settings(LANTMATERIET_HISTORICAL_SHEETS={"FTP_HOST": "ftp.example", "ROOT": str(self.root), "PRELOAD_RADIUS_METRES": 1000})
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        lantmateriet_kartblad.INDEX_MEMORY.clear()
        self.index = {
            "version": lantmateriet_kartblad.INDEX_VERSION,
            "ekonomiska": [
                {"id": f"7f{n}a-1950", "sheet": f"7f{n}a", "years": "1950", "order": [1950, 0], "path": "", "bbox": [17.0 + n / 100, 60.0, 17.01 + n / 100, 60.01]}
                for n in range(20)
            ],
            "haradsekonomiska": [],
            "generalstabskartan": [],
        }
        (self.root / "index.json").write_text(json.dumps(self.index), "utf-8")

    def _store(self, edition_id, tiles=()):
        folder = lantmateriet_kartblad._tiles_dir("ekonomiska", edition_id)
        folder.mkdir(parents=True)
        for (z, x, y), data in tiles:
            (folder / str(z) / str(x)).mkdir(parents=True, exist_ok=True)
            (folder / str(z) / str(x) / f"{y}.webp").write_bytes(data)
        (folder / "done").write_text("1 11", "utf-8")

    def test_tiles_stored_without_any_or_from_a_higher_zoom_are_not_ready(self):
        for edition_id, done in (("7f0a-1950", "0 11"), ("7f1a-1950", "120"), ("7f2a-1950", "0")):
            folder = lantmateriet_kartblad._tiles_dir("ekonomiska", edition_id)
            folder.mkdir(parents=True)
            (folder / "done").write_text(done, "utf-8")
        self.assertFalse(lantmateriet_kartblad.is_ready("ekonomiska", "7f0a-1950"))
        self.assertTrue(lantmateriet_kartblad.is_ready("ekonomiska", "7f1a-1950"))
        self.assertFalse(lantmateriet_kartblad.is_ready("ekonomiska", "7f2a-1950"))
        folder = lantmateriet_kartblad._tiles_dir("generalstabskartan", "J243-92-1")
        folder.mkdir(parents=True)
        (folder / "done").write_text("120", "utf-8")
        self.assertFalse(lantmateriet_kartblad.is_ready("generalstabskartan", "J243-92-1"))
        (folder / "done").write_text("150 9", "utf-8")
        self.assertTrue(lantmateriet_kartblad.is_ready("generalstabskartan", "J243-92-1"))

    def test_a_tile_before_the_index_is_read_is_empty_and_not_complete(self):
        (self.root / "index.json").unlink()
        data, complete = lantmateriet_kartblad.tile("haradsekonomiska", None, 15, 17881, 10108)
        self.assertEqual(data[8:12], b"WEBP")
        self.assertFalse(complete)

    def test_a_missing_index_is_read_at_once_but_queued_once_an_hour(self):
        (self.root / "index.json").unlink()
        with mock.patch("origo.tasks.build_historical_sheet_index") as build:
            for _ in range(2):
                with self.assertRaises(lantmateriet_kartblad.SheetIndexNotReadyError):
                    lantmateriet_kartblad.view_status("ekonomiska", (17.0, 60.0, 17.025, 60.01), None)
        build.enqueue.assert_called_once_with()

    def test_an_index_of_the_old_layout_is_read_again(self):
        del self.index["version"]
        (self.root / "index.json").write_text(json.dumps(self.index), "utf-8")
        os.utime(self.root / "index.json", (1, 1))
        with mock.patch("origo.tasks.build_historical_sheet_index") as build:
            with self.assertRaises(lantmateriet_kartblad.SheetIndexNotReadyError):
                lantmateriet_kartblad.view_status("ekonomiska", (17.0, 60.0, 17.025, 60.01), None)
        build.enqueue.assert_called_once_with()

    VIEW = (17.0, 60.0, 17.025, 60.01)  # 7f0a, 7f1a and 7f2a

    def test_the_status_queues_the_sheets_in_view_not_stored_yet_once(self):
        self._store("7f0a-1950")
        caches["geodata"].set(
            lantmateriet_kartblad._queued_key("ekonomiska", "7f1a-1950"), {"queued": time.time(), "wanted": None}
        )
        with mock.patch("origo.tasks.prepare_historical_sheet") as task:
            for _ in range(2):
                status = lantmateriet_kartblad.view_status("ekonomiska", self.VIEW, None)
        task.enqueue.assert_called_once_with("ekonomiska", "7f2a-1950", on_demand=True)
        self.assertEqual(
            {k: status[k] for k in ("total", "ready", "preparing", "too_many", "failed", "retrying")},
            {"total": 3, "ready": 1, "preparing": 2, "too_many": 0, "failed": 0, "retrying": 0},
        )
        self.assertEqual(status["years"], [1950])
        stored = lantmateriet_kartblad._done_path("ekonomiska", "7f0a-1950").stat().st_mtime
        self.assertEqual(status["stored"], stored)

    def test_a_sheet_queued_so_long_ago_that_its_task_died_is_queued_again(self):
        key = lantmateriet_kartblad._queued_key("ekonomiska", "7f1a-1950")
        caches["geodata"].set(key, {"queued": time.time() - lantmateriet_kartblad.QUEUED_SECONDS - 1, "wanted": 0})
        with mock.patch("origo.tasks.prepare_historical_sheet") as task:
            lantmateriet_kartblad.view_status("ekonomiska", self.VIEW, None)
        self.assertIn(mock.call("ekonomiska", "7f1a-1950", on_demand=True), task.enqueue.call_args_list)

    def test_a_sheet_whose_fetch_failed_is_not_queued_until_it_is_retried(self):
        caches["geodata"].set(lantmateriet_kartblad._retry_key("ekonomiska", "7f1a-1950"), "down")
        with mock.patch("origo.tasks.prepare_historical_sheet") as task:
            status = lantmateriet_kartblad.view_status("ekonomiska", self.VIEW, None)
        self.assertNotIn(mock.call("ekonomiska", "7f1a-1950", on_demand=True), task.enqueue.call_args_list)
        self.assertEqual((status["retrying"], status["preparing"]), (1, 2))

    def test_a_sheet_marked_unreadable_long_ago_is_tried_again(self):
        path = lantmateriet_kartblad._failed_path("ekonomiska", "7f1a-1950")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("SheetError: frame", "utf-8")
        self.assertTrue(lantmateriet_kartblad._failed("ekonomiska", "7f1a-1950"))
        old = time.time() - lantmateriet_kartblad.FAILED_SECONDS - 1
        os.utime(path, (old, old))
        self.assertFalse(lantmateriet_kartblad._failed("ekonomiska", "7f1a-1950"))

    def test_a_view_s_sheet_is_not_prepared_when_no_view_shows_it_any_longer(self):
        key = lantmateriet_kartblad._queued_key("ekonomiska", "7f1a-1950")
        caches["geodata"].set(key, {"queued": time.time(), "wanted": time.time() - 1})
        with mock.patch.object(lantmateriet_kartblad, "_fetch_copy") as fetch:
            self.assertFalse(lantmateriet_kartblad.prepare_sheet("ekonomiska", "7f1a-1950", on_demand=True))
        fetch.assert_not_called()
        self.assertIsNone(caches["geodata"].get(key))

    def test_a_failed_fetch_is_tried_again_later_and_an_unreadable_scan_is_marked(self):
        cache = caches["geodata"]
        fetch_error = lantmateriet_kartblad.SheetFetchError("down")
        with mock.patch.object(lantmateriet_kartblad, "_fetch_copy", side_effect=fetch_error):
            with self.assertRaises(lantmateriet_kartblad.SheetFetchError):
                lantmateriet_kartblad.prepare_sheet("ekonomiska", "7f1a-1950")
        self.assertTrue(cache.get(lantmateriet_kartblad._retry_key("ekonomiska", "7f1a-1950")))
        self.assertFalse(lantmateriet_kartblad._failed_path("ekonomiska", "7f1a-1950").exists())
        with mock.patch.object(lantmateriet_kartblad, "_fetch_copy", side_effect=MemoryError()):
            with self.assertRaises(MemoryError):
                lantmateriet_kartblad.prepare_sheet("ekonomiska", "7f2a-1950")
        self.assertTrue(cache.get(lantmateriet_kartblad._retry_key("ekonomiska", "7f2a-1950")))
        self.assertFalse(lantmateriet_kartblad._failed_path("ekonomiska", "7f2a-1950").exists())
        unreadable = lantmateriet_kartblad.SheetError("no frame")
        with mock.patch.object(lantmateriet_kartblad, "_fetch_copy", side_effect=unreadable):
            with self.assertRaises(lantmateriet_kartblad.SheetError):
                lantmateriet_kartblad.prepare_sheet("ekonomiska", "7f3a-1950")
        self.assertTrue(lantmateriet_kartblad._failed("ekonomiska", "7f3a-1950"))

    def test_the_index_is_read_by_one_task_at_a_time(self):
        caches["geodata"].add(lantmateriet_kartblad.INDEX_BUILDING_KEY, True)
        with mock.patch.object(lantmateriet_kartblad, "_read_index") as read:
            self.assertIsNone(lantmateriet_kartblad.refresh_index())
        read.assert_not_called()

    def test_leftovers_of_a_task_that_died_are_removed_but_not_running_work(self):
        old_fetch = self.root / "ekonomiska" / "tmpabc"
        old_tiles = self.root / "ekonomiska" / "tiles" / ".7f1a-1950-0123"
        running = self.root / "ekonomiska" / "tmpnew"
        for folder in (old_fetch, old_tiles, running):
            folder.mkdir(parents=True)
        old = time.time() - 2 * 24 * 60 * 60
        for folder in (old_fetch, old_tiles):
            os.utime(folder, (old, old))
        self.assertEqual(lantmateriet_kartblad.remove_leftovers(), 2)
        self.assertEqual([old_fetch.exists(), old_tiles.exists(), running.exists()], [False, False, True])

    def test_a_view_with_too_many_sheets_not_stored_queues_none(self):
        self._store("7f0a-1950")
        with mock.patch.object(lantmateriet_kartblad, "MAX_ON_DEMAND", 1), mock.patch("origo.tasks.prepare_historical_sheet") as task:
            status = lantmateriet_kartblad.view_status("ekonomiska", (17.0, 60.0, 17.025, 60.01), None)
        task.enqueue.assert_not_called()
        self.assertEqual(
            {k: status[k] for k in ("total", "ready", "preparing", "too_many")},
            {"total": 3, "ready": 1, "preparing": 0, "too_many": 2},
        )

    def test_the_preload_queues_what_is_missing_once(self):
        self._store("7f0a-1950")
        with mock.patch("origo.tasks.prepare_historical_sheet") as task:
            lantmateriet_kartblad.preload_around(17.005, 60.005)
            lantmateriet_kartblad.preload_around(17.005, 60.005)
        queued = sorted(call.args for call in task.enqueue.call_args_list)
        self.assertNotIn(("ekonomiska", "7f0a-1950"), queued)
        self.assertEqual(len(queued), len(set(queued)))
        self.assertIn(("ekonomiska", "7f1a-1950"), queued)

    def test_a_stored_tile_is_sent_as_it_is_and_is_complete(self):
        z, x, y = 15, *lantmateriet_kartblad._tile_of(17.005, 60.005, 15)
        stored = lantmateriet_kartblad._encode(numpy.full((4, 512, 512), 200, dtype="uint8"))
        for n in range(20):
            self._store(f"7f{n}a-1950", [((z, x, y), stored)] if n == 0 else [])
        data, complete = lantmateriet_kartblad.tile("ekonomiska", None, z, x, y)
        self.assertEqual(data, stored)
        self.assertTrue(complete)

    def test_a_tile_waiting_for_a_sheet_is_not_complete(self):
        z, x, y = 15, *lantmateriet_kartblad._tile_of(17.005, 60.005, 15)
        _, complete = lantmateriet_kartblad.tile("ekonomiska", None, z, x, y)
        self.assertFalse(complete)


ISOF = {"PLACE_NAME_URL": "https://names.example/v1", "LEGEND_URL": "https://legends.example/api/es"}


@override_settings(CACHES=LOCMEM, ISOF=ISOF)
class IsofTests(SimpleTestCase):
    def setUp(self):
        caches["geodata"].clear()

    def test_the_parish_of_that_name_nearest_the_place_is_taken(self):
        # Two parishes named Tuna; the place lies by the Uppland one.
        parishes = [
            {"id": 1, "name": "Tuna sn", "lon": 16.0, "lat": 62.5},
            {"id": 2, "name": "Tuna sn", "lon": 17.9, "lat": 60.0},
            {"id": 3, "name": "Alunda sn", "lon": 18.07, "lat": 60.07},
        ]
        self.assertEqual(isof._nearest(parishes, "Tuna", 17.95, 60.02)["id"], 2)
        self.assertIsNone(isof._nearest(parishes, "Stavby", 18.0, 60.0))

    def test_the_oldest_attestation_is_read_from_its_date(self):
        # Verified live: "13120000" is 1312, "14090723" is 23 July 1409.
        self.assertEqual([isof._year(v) for v in ("13120000", "14090723", None, "1312", "1312-01-")],
                         [1312, 1409, None, None, None])

    def test_a_settlement_s_cards_with_a_scan_are_given_oldest_first(self):
        parishes = [{"id": 1745, "name": "Alunda sn", "longitude": 18.069668, "latitude": 60.071689}]
        names = {"place_names": [
            {"id": 451337, "place_name": "Foghammar", "place_type": "bebyggelse"},
            {"id": 451339, "place_name": "Foghammarsån", "place_type": "vattendrag"},
        ]}
        cards = {"place_name_basis": [
            {"id": 2, "evidence_year_oldest": "14090723", "has_front_side_image": True},
            {"id": 1, "evidence_year_oldest": "13120000", "has_front_side_image": True},
            {"id": 3, "evidence_year_oldest": None, "has_front_side_image": False},
        ]}

        def fake_get(url, params=None, **kwargs):
            if url.endswith("/parishes"):
                return FakeResponse(payload=parishes)
            if url.endswith("/place-names"):
                self.assertEqual((params["parish-id"], params["place-name"]), (1745, "Foghammar"))
                return FakeResponse(payload=names)
            self.assertEqual(params["place-name-id"], 451337)
            return FakeResponse(payload=cards)

        with mock.patch("requests.get", side_effect=fake_get):
            result = isof.place_names("Alunda", "Foghammar", 18.07, 60.06)

        self.assertEqual(result["parish"], "Alunda sn")
        [name] = result["names"]
        self.assertEqual((name["name"], name["oldest_year"]), ("Foghammar", 1312))
        self.assertEqual([card["id"] for card in name["cards"]], [1, 2])
        self.assertEqual(name["cards"][0]["image"], "https://names.example/v1/place-name-basis/1/image/front-side")

    def test_the_parishes_with_legends_are_map_points_read_once(self):
        parishes = {"data": [
            {"id": "2095", "name": "Östervåla sn", "location": [60.176, 17.191], "doc_count": 1},
            {"id": "2289", "name": "Upphärads sn", "location": [58.164, 12.292], "doc_count": 154},
        ]}
        with mock.patch("requests.get", return_value=FakeResponse(payload=parishes)) as get:
            first = isof.legend_parishes_in_bbox((17.0, 59.5, 18.5, 60.5))
            isof.legend_parishes_in_bbox((12.0, 58.0, 12.5, 58.5))
        self.assertEqual(get.call_count, 1)
        self.assertEqual(first, [{"id": "isof/2095", "kind": "legends", "name": "Östervåla sn",
                                  "lon": 17.191, "lat": 60.176, "count": 1}])

    def test_legends_of_the_parish_are_read_with_their_text(self):
        parishes = {"data": [{"id": "2095", "name": "Östervåla sn", "location": [60.176, 17.191]}]}
        documents = {"data": [
            {"_source": {"id": "1", "title": "Den arbetsgirige bonden", "text": "Det var en bonde …",
                         "year": "1928-01-01", "taxonomy": [{"name": "Kloka"}], "source": "Odstedt 2004"}},
            {"_source": {"id": "2", "title": "Utan text", "text": ""}},
        ]}

        def fake_get(url, params=None, **kwargs):
            if url.endswith("/socken/"):
                return FakeResponse(payload=parishes)
            self.assertEqual(params["socken_id"], "2095")
            return FakeResponse(payload=documents)

        with mock.patch("requests.get", side_effect=fake_get):
            result = isof.parish_legends("2095")

        self.assertEqual((result["id"], result["kind"], result["name"]), ("isof/2095", "legends", "Östervåla sn"))
        self.assertEqual(result["legends"], [{
            "id": "1", "title": "Den arbetsgirige bonden", "text": "Det var en bonde …", "year": 1928,
            "categories": ["Kloka"], "source": "Odstedt 2004",
        }])


WIKIDATA = {"SPARQL_URL": "https://sparql.example/sparql"}


def _binding(**values):
    return {name: {"value": value} for name, value in values.items()}


@override_settings(CACHES=LOCMEM, WIKIDATA=WIKIDATA)
class WikidataTests(SimpleTestCase):
    def setUp(self):
        caches["geodata"].clear()
        caches["default"].clear()

    def test_manors_in_a_view_with_the_bbr_facility_they_are(self):
        # As answered live for Västra Ryd: Granhammar is a listed building, Tranbygge not.
        rows = [
            _binding(item="http://www.wikidata.org/entity/Q5595755", itemLabel="Granhammars slott",
                     coord="Point(17.7770 59.5190)", soch="raa/bbr/21300000013545"),
            _binding(item="http://www.wikidata.org/entity/Q5595755", itemLabel="Granhammars slott",
                     coord="Point(17.7770 59.5190)", soch="raa/bbr/21300000013545"),
            _binding(item="http://www.wikidata.org/entity/Q10701246", itemLabel="Tranbygge",
                     coord="Point(17.73944444 59.54916667)"),
            _binding(item="http://www.wikidata.org/entity/Q1", itemLabel="Utanför", coord="Point(17.9 59.9)"),
        ]
        with mock.patch("requests.get", return_value=FakeResponse(payload={"results": {"bindings": rows}})) as get:
            manors = wikidata.manors_in_bbox((17.70, 59.48, 17.85, 59.56))

        self.assertEqual(get.call_count, 2)  # two 0.5° tiles, across 59.5° N; each manor once
        self.assertEqual(
            [(m["id"], m["name"], m["same_as"]) for m in manors],
            [("wikidata/Q5595755", "Granhammars slott", ["bbr/21300000013545"]), ("wikidata/Q10701246", "Tranbygge", [])],
        )

    def test_a_listed_building_s_facility_is_read_from_k_samsok(self):
        record = {"field": [
            {"name": "itemId", "content": "http://kulturarvsdata.se/raa/bbr/21400000696485"},
            {"name": "itemLabel", "content": "GRANHAMMARS HERRGÅRD"},
            {"name": "serviceName", "content": "bbrb"},
            {"name": "isPartOf", "content": "http://kulturarvsdata.se/raa/bbr/21300000013545"},
            {"name": "lon", "content": 17.7774},
            {"name": "lat", "content": 59.5188},
        ]}
        self.assertEqual(ksamsok._item(record)["part_of"], ["bbr/21300000013545"])

    def test_a_manor_with_its_article_picture_and_founding_year(self):
        rows = [
            _binding(itemLabel="Granhammars slott", itemDescription="herrgård i Västra Ryds socken",
                     coord="Point(17.7770 59.5190)", typeLabel="herrgård", inception="1752-01-01T00:00:00Z",
                     image="http://commons.wikimedia.org/wiki/Special:FilePath/Granhammar.jpg",
                     article="https://sv.wikipedia.org/wiki/Granhammars_slott"),
            _binding(itemLabel="Granhammars slott", coord="Point(17.7770 59.5190)", typeLabel="säteri",
                     inception="1700-01-01T00:00:00Z"),
        ]
        with mock.patch("requests.get", return_value=FakeResponse(payload={"results": {"bindings": rows}})):
            manor = wikidata.manor("Q5595755")

        self.assertEqual(manor["url"], "https://sv.wikipedia.org/wiki/Granhammars_slott")
        self.assertEqual(manor["manor"]["types"], ["herrgård", "säteri"])
        self.assertEqual(manor["manor"]["inception"], 1700)
        self.assertEqual(manor["manor"]["image"], "http://commons.wikimedia.org/wiki/Special:FilePath/Granhammar.jpg?width=640")

    def test_an_id_that_is_no_item_is_not_asked_for(self):
        with mock.patch("requests.get") as get:
            self.assertIsNone(wikidata.manor("Q1 } ; DROP"))
        get.assert_not_called()


RUNOR = {"URL": "https://runor.example/api", "EDITION": "2020"}


@override_settings(CACHES=LOCMEM, KSAMSOK={"URL": "https://ksamsok.example/api"}, RUNOR=RUNOR)
class RuneTests(SimpleTestCase):
    def setUp(self):
        caches["geodata"].clear()
        caches["default"].clear()

    @staticmethod
    def _rune(uuid, name, remains, lon=18.0685, lat=60.06):
        return {"field": [
            {"name": "itemId", "content": f"http://kulturarvsdata.se/uu/srdb/{uuid}"},
            {"name": "itemLabel", "content": name},
            {"name": "serviceName", "content": "srdb"},
            *({"name": "sameAs", "content": f"http://kulturarvsdata.se/raa/lamning/{r}"} for r in remains),
            {"name": "lon", "content": lon},
            {"name": "lat", "content": lat},
        ]}

    def test_an_inscription_is_read_with_its_remains(self):
        item = ksamsok._item(self._rune("c4cdaa0f-def8-49c0-a10a-f331cdbfcd54", "U 1126, Alunda kyrka",
                                        ["27744ae6-6ca1-498b-a2a5-88abe3ffa456"]))
        self.assertEqual((item["id"], item["kind"]), ("srdb/c4cdaa0f-def8-49c0-a10a-f331cdbfcd54", "rune"))
        self.assertEqual(item["remains"], ["lamning/27744ae6-6ca1-498b-a2a5-88abe3ffa456"])

    def test_a_remain_with_an_inscription_is_a_rune_dot_and_the_inscription_is_not_shown_twice(self):
        # As around Alunda: U 1126 has its Runristning, U 1125 its Runristning
        # and the grave field it stands in, U 1130 Klev no remain.
        items = [
            {"id": "lamning/a", "kind": "remain", "name": "Runristning", "lon": 18.0685, "lat": 60.06},
            {"id": "lamning/b", "kind": "remain", "name": "Runristning", "lon": 18.0706, "lat": 60.0303},
            {"id": "lamning/c", "kind": "remain", "name": "Grav- och boplatsområde", "lon": 18.0705, "lat": 60.0302},
            {"id": "lamning/d", "kind": "remain", "name": "Husgrund, historisk tid", "lon": 18.05, "lat": 60.05},
            {"id": "srdb/1", "kind": "rune", "name": "U 1126", "lon": 18.0685, "lat": 60.06, "remains": ["lamning/a"]},
            {"id": "srdb/2", "kind": "rune", "name": "U 1125", "lon": 18.0706, "lat": 60.0303,
             "remains": ["lamning/b", "lamning/c"]},
            {"id": "srdb/3", "kind": "rune", "name": "U 1130", "lon": 18.0628, "lat": 60.0561, "remains": []},
        ]
        with mock.patch.object(ksamsok, "_items_around", return_value=items):
            shown = ksamsok.sites_in_bbox((18.0, 60.0, 18.1, 60.1))
        self.assertEqual(
            sorted((s["id"], s["kind"]) for s in shown),
            [("lamning/a", "rune"), ("lamning/b", "rune"), ("lamning/c", "remain"),
             ("lamning/d", "remain"), ("srdb/3", "rune")],
        )

    def test_an_inscription_is_found_in_runor_by_its_uri(self):
        uri = "http://kulturarvsdata.se/uu/srdb/c4cdaa0f-def8-49c0-a10a-f331cdbfcd54"
        nearby = [
            {"inscription_id": "i-1126", "uri": uri, "signum": "U 1126"},
            {"inscription_id": "i-1129", "uri": "http://kulturarvsdata.se/uu/srdb/other", "signum": "U 1129"},
        ]
        record = {
            "inscription_id": "i-1126", "uri": uri, "signum1": "U", "signum2": "1126", "artefact": "Runsten",
            "period": {"sv": "Vikingatid"}, "material": {"material_free_text": "Granit"},
            "profile_style": [{"style": "Pr 3"}, {"style": "Pr 4"}], "carver": [], "extant": True,
            "original_location": {"original": False}, "placement": "Inmurad i östra sakristimuren.",
            "notes": ["Nonsensinskrift."],
            "runic_texts": [{"reading": "uluiu", "interpretations": [], "translations": [
                {"translation": "…", "language": {"sv": "Engelska"}}]}],
        }
        images = [{"thumbnail_url": "https://pub.example/1/miniatyr", "url": "https://pub.example/1",
                   "src_url": "https://pub.example/visa/1", "description": "Alunda kyrka. U 1128, U 1126."}]

        def fake_get(url, params=None, **kwargs):
            if url.endswith("/snrd/map"):
                return FakeResponse(payload=nearby)
            if url.endswith("/snrd/inscriptions/i-1126"):
                return FakeResponse(payload=record)
            if url.endswith("/runor/relations/images"):
                self.assertEqual(params["uri"], uri)
                return FakeResponse(payload=images)
            raise AssertionError(f"unexpected request {url}")

        with mock.patch("requests.get", side_effect=fake_get) as get:
            [found] = runor.inscriptions([uri], 18.0685, 60.06)
            runor.inscriptions([uri], 18.0685, 60.06)

        self.assertEqual(get.call_count, 3)  # the second time all from the cache
        self.assertEqual((found["signum"], found["style"], found["extant"], found["original_place"]),
                         ("U 1126", "Pr 3, Pr 4", True, False))
        self.assertEqual(found["images"]["images"][0]["image"], "https://pub.example/1")
        self.assertEqual(found["texts"][0]["translations"], [{"language": "Engelska", "text": "…"}])

    def test_the_pictures_are_given_a_page_at_a_time_from_one_request(self):
        # Runor gives every picture at once (Sö 101 has 214); they are paged here.
        uuid = "6017d525-9c49-4e43-af2d-977f10acc1ee"
        record = {"inscription_id": uuid, "uri": "http://kulturarvsdata.se/uu/srdb/x"}
        images = [{"thumbnail_url": f"https://pub.example/{n}/miniatyr", "url": f"https://pub.example/{n}"}
                  for n in range(30)]

        def fake_get(url, params=None, **kwargs):
            if url.endswith(f"/snrd/inscriptions/{uuid}"):
                return FakeResponse(payload=record)
            return FakeResponse(payload=images)

        with mock.patch("requests.get", side_effect=fake_get) as get:
            first = runor.images_page(uuid, 1)
            last = runor.images_page(uuid, 3)
            beyond = runor.images_page(uuid, 9)

        self.assertEqual(get.call_count, 2)  # the record and the pictures, once each
        self.assertEqual((len(first["images"]), first["pages"], first["count"]), (12, 3, 30))
        self.assertEqual([i["image"] for i in last["images"]], [f"https://pub.example/{n}" for n in range(24, 30)])
        self.assertEqual(beyond["page"], 3)
        self.assertIsNone(runor.images_page("../../x", 1))
