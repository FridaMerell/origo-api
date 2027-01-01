"""Checklist and observation serializers."""
from urllib.parse import urlsplit

from rest_framework import serializers

from tempus.models import Checklist, ChecklistItem, Observation, Species, SpeciesCategory
from tempus.models.checklists import Locale
from tempus.services.checklists import (
    checklist_is_closed,
    link_observation_to_checklists,
    record_checklist_sighting,
    sync_observations_to_checklists,
)

from .common import validate_geojson
from .species import SpeciesReferenceField


class ChecklistSerializer(serializers.ModelSerializer):
    user = serializers.PrimaryKeyRelatedField(read_only=True)
    species_count = serializers.SerializerMethodField()
    completed_species_count = serializers.SerializerMethodField()
    # Slutdatumet har passerat: inga nya registreringar mot checklistan.
    is_closed = serializers.SerializerMethodField()
    species = serializers.ListField(
        child=serializers.UUIDField(), write_only=True, required=False, default=list
    )
    species_category_taxon_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        write_only=True,
        required=False,
        default=list,
    )
    species_category_ids = serializers.ListField(
        child=serializers.UUIDField(),
        write_only=True,
        required=False,
        default=list,
    )

    class Meta:
        model = Checklist
        fields = [
            "id",
            "user",
            "name",
            "description",
            "species_count",
            "completed_species_count",
            "start_date",
            "end_date",
            "is_closed",
            "auto_add",
            "geo_area",
            "route",
            "species",
            "species_category_ids",
            "species_category_taxon_ids",
            "created_at",
            "updated_at",
            "locale"
        ]
        read_only_fields = ["id", "user", "created_at", "updated_at"]

    def get_is_closed(self, obj):
        return checklist_is_closed(obj)

    def get_species_count(self, obj):
        return obj.items.values("species").distinct().count()

    def get_completed_species_count(self, obj):
        return obj.items.filter(observations__isnull=False).distinct().count()

    def validate(self, attrs):
        attrs = super().validate(attrs)
        start = attrs.get("start_date", getattr(self.instance, "start_date", None))
        end = attrs.get("end_date", getattr(self.instance, "end_date", None))
        if start and end and end < start:
            raise serializers.ValidationError(
                {"end_date": "The end date cannot be before the start date."}
            )
        species_fields = (
            "species",
            "species_category_ids",
            "species_category_taxon_ids",
        )
        has_species_input = any(field in attrs for field in species_fields)
        species_ids = set(attrs.get("species", []))
        category_ids = set(attrs.get("species_category_ids", []))
        category_taxon_ids = set(attrs.get("species_category_taxon_ids", []))
        if self.instance is None and not (
            species_ids or category_ids or category_taxon_ids
        ):
            raise serializers.ValidationError(
                {"species": "Provide at least one species or species category."}
            )

        if self.instance is not None and not has_species_input:
            attrs["_category_species_ids"] = set()
            return attrs

        existing_species = set(
            Species.objects.filter(pk__in=species_ids).values_list("pk", flat=True)
        )
        if existing_species != species_ids:
            raise serializers.ValidationError(
                {"species": "One or more species do not exist."}
            )

        categories = list(SpeciesCategory.objects.filter(pk__in=category_ids))
        if len(categories) != len(category_ids):
            raise serializers.ValidationError(
                {"species_category_ids": "One or more categories do not exist."}
            )
        taxon_categories = list(
            SpeciesCategory.objects.filter(taxon_id__in=category_taxon_ids)
        )
        if len(taxon_categories) != len(category_taxon_ids):
            raise serializers.ValidationError(
                {"species_category_taxon_ids": "One or more categories do not exist."}
            )
        categories.extend(taxon_categories)
        attrs["_category_species_ids"] = {
            species_id
            for category in categories
            for species_id in category.effective_species_ids()
        }
        return attrs

    def create(self, validated_data):
        species_ids = set(validated_data.pop("species", []))
        category_species_ids = validated_data.pop("_category_species_ids", set())
        validated_data.pop("species_category_ids", None)
        validated_data.pop("species_category_taxon_ids", None)
        checklist = super().create(validated_data)
        all_species_ids = species_ids | category_species_ids
        ChecklistItem.objects.bulk_create(
            [
                ChecklistItem(
                    checklist=checklist,
                    species_id=species_id,
                    sequence=sequence,
                    notes="",
                )
                for sequence, species_id in enumerate(sorted(all_species_ids), start=1)
            ]
        )

        self.backfill_observations(checklist)
        return checklist

    def update(self, instance, validated_data):
        species_ids = set(validated_data.pop("species", []))
        category_species_ids = validated_data.pop("_category_species_ids", set())
        validated_data.pop("species_category_ids", None)
        validated_data.pop("species_category_taxon_ids", None)
        instance = super().update(instance, validated_data)
        all_species_ids = species_ids | category_species_ids
        existing_items = {item.species_id: item for item in instance.items.all()}
        new_items = []
        for sequence, species_id in enumerate(sorted(all_species_ids), start=1):
            if species_id in existing_items:
                item = existing_items[species_id]
                item.sequence = sequence
                item.save(update_fields=["sequence"])
            else:
                new_items.append(
                    ChecklistItem(
                        checklist=instance,
                        species_id=species_id,
                        sequence=sequence,
                        notes="",
                    )
                )
        if new_items:
            ChecklistItem.objects.bulk_create(new_items)

        self.backfill_observations(instance)
        return instance

    def validate_route(self, route):
        if route is not None and route.user_id != self.context["request"].user.pk:
            raise serializers.ValidationError("The route does not belong to you.")
        return route

    def validate_locale(self, locale):
        user = self.context["request"].user
        if locale is not None and locale.is_private and locale.user_id != user.pk:
            raise serializers.ValidationError("The locale is private.")
        return locale

    def backfill_observations(self, checklist):
        """Link qualifying existing observations to this checklist's items."""
        sync_observations_to_checklists(
            user=checklist.user,
            checklist=checklist,
        )


class ChecklistItemSerializer(serializers.ModelSerializer):
    is_completed = serializers.BooleanField(read_only=True)

    class Meta:
        model = ChecklistItem
        fields = [
            "id",
            "checklist",
            "species",
            "sequence",
            "notes",
            "is_completed",
        ]
        read_only_fields = ["id", "is_completed"]

    def validate_checklist(self, checklist):
        if checklist.user_id != self.context["request"].user.pk:
            raise serializers.ValidationError("The checklist does not belong to you.")
        return checklist

    def create(self, validated_data):
        item = super().create(validated_data)
        sync_observations_to_checklists(
            user=item.checklist.user,
            checklist=item.checklist,
        )
        return item

    def update(self, instance, validated_data):
        item = super().update(instance, validated_data)
        sync_observations_to_checklists(
            user=item.checklist.user,
            checklist=item.checklist,
        )
        return item

class ChecklistRegisterItemSerializer(serializers.ModelSerializer):
    species_id = serializers.UUIDField(read_only=True)
    swedish_name = serializers.CharField(source="species.swedish_name", read_only=True)
    scientific_name = serializers.CharField(
        source="species.scientific_name", read_only=True
    )
    dyntaxa_taxon_id = serializers.IntegerField(
        source="species.dyntaxa_taxon_id", read_only=True
    )
    is_observed = serializers.BooleanField(read_only=True)
    latest_observation_id = serializers.UUIDField(read_only=True, allow_null=True)

    class Meta:
        model = ChecklistItem
        fields = [
            "id",
            "sequence",
            "notes",
            "species_id",
            "swedish_name",
            "scientific_name",
            "dyntaxa_taxon_id",
            "is_observed",
            "latest_observation_id",
        ]


class ObservationSpeciesDetailSerializer(serializers.ModelSerializer):
    class Meta:
        model = Species
        fields = ["dyntaxa_taxon_id", "swedish_name"]


class ObservationSerializer(serializers.ModelSerializer):
    user = serializers.PrimaryKeyRelatedField(read_only=True)
    # Omitted on create, the locale is derived from ``location``; when sent it is
    # kept as chosen, even if the position lies just outside the locale.
    locale = serializers.PrimaryKeyRelatedField(
        queryset=Locale.objects.all(), allow_null=True, required=False
    )
    species = SpeciesReferenceField(
        queryset=Species.objects.all(),
        style={"base_template": "input.html"},
    )
    species_detail = ObservationSpeciesDetailSerializer(source="species", read_only=True)
    checklist_names = serializers.SerializerMethodField()
    checklist_items = serializers.PrimaryKeyRelatedField(
        many=True,
        queryset=ChecklistItem.objects.all(),
        required=False,
    )

    class Meta:
        model = Observation
        fields = [
            "id",
            "user",
            "species",
            "species_detail",
            "checklist_items",
            "locale",
            "observed_at",
            "location",
            "checklist_names",
            "count",
            "life_stage",
            "notes",
            "photos",
            "created_at",
        ]
        read_only_fields = ["id", "user", "created_at", "checklist_names"]

    def validate(self, attrs):
        items = attrs.get("checklist_items")
        species = attrs.get("species") or getattr(self.instance, "species", None)
        if items is None and self.instance is not None and "species" in attrs:
            items = list(self.instance.checklist_items.all())
        if items is not None:
            user = self.context["request"].user
            if any(item.checklist.user_id != user.pk for item in items):
                raise serializers.ValidationError(
                    {"checklist_items": "Every checklist must belong to you."}
                )
            if species and any(item.species_id != species.pk for item in items):
                raise serializers.ValidationError(
                    {"checklist_items": "Every item must match the observed species."}
                )
            # Only newly added items are checked, so an observation already on a
            # closed checklist can still be saved with its existing items.
            existing_ids = (
                set(self.instance.checklist_items.values_list("pk", flat=True))
                if self.instance is not None
                else set()
            )
            if any(
                item.pk not in existing_ids and checklist_is_closed(item.checklist)
                for item in items
            ):
                raise serializers.ValidationError(
                    {"checklist_items": "The checklist's end date has passed."}
                )
        return attrs

    def get_checklist_names(self, obj):
        return [item.checklist.name for item in obj.checklist_items.all()]

    def validate_photos(self, value):
        """Photos are uploaded into the observation's own folder, so they can only be set once it exists."""
        if not value:
            return value
        if self.instance is None:
            raise serializers.ValidationError("Photos can only be added to a saved observation.")
        # Paths are tempus/<user>/<taxon>/<observation>/<file>. The taxon is not
        # checked: photos stay in the old taxon's folder if the species changes.
        observation = self.instance
        user_folder = f"/tempus/{observation.user_id}/"
        observation_folder = f"/{observation.pk}/"
        for path in value:
            folder = urlsplit(path).path
            if user_folder not in folder or observation_folder not in folder:
                raise serializers.ValidationError("Every photo must belong to this observation.")
        return value

    def validate_location(self, value):
        return validate_geojson(value, "Point")

    def validate_locale(self, locale):
        user = self.context["request"].user
        if locale is not None and locale.is_private and locale.user_id != user.pk:
            raise serializers.ValidationError("The locale is private.")
        return locale

    def create(self, validated_data):
        items = validated_data.pop("checklist_items", [])
        user = validated_data.pop("user")
        # validate_photos only lets an empty list through on create.
        validated_data.pop("photos", None)
        if items:
            validated_data.pop("species")
            return record_checklist_sighting(
                user=user,
                checklist_items=items,
                **validated_data,
            )
        observation = Observation.objects.create(user=user, **validated_data)
        link_observation_to_checklists(observation)
        return observation

    def update(self, instance, validated_data):
        items = validated_data.pop("checklist_items", None)
        instance = super().update(instance, validated_data)
        if items is not None:
            instance.checklist_items.set(items)
        if "species" in validated_data:
            # A corrected identification applies to the recordings of this observation too.
            instance.recordings.exclude(species=instance.species).update(species=instance.species)
        link_observation_to_checklists(instance)
        return instance


class PublicObservationSerializer(serializers.ModelSerializer):
    """Read-only view of any user's observation, without private checklist data."""

    user = serializers.PrimaryKeyRelatedField(read_only=True)
    username = serializers.CharField(source="user.username", read_only=True)
    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)
    species_detail = ObservationSpeciesDetailSerializer(source="species", read_only=True)

    class Meta:
        model = Observation
        fields = [
            "id",
            "user",
            "username",
            "first_name",
            "last_name",
            "species",
            "species_detail",
            "observed_at",
            "location",
            "count",
            "life_stage",
            "notes",
            "photos",
            "created_at",
        ]
        read_only_fields = fields

