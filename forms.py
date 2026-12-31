from flask_wtf import FlaskForm
from wtforms import Field, StringField, TextAreaField, FloatField, BooleanField, SelectField, SelectMultipleField
from wtforms import FieldList, FormField, HiddenField, SubmitField, MultipleFileField, Form
from wtforms import IntegerField as _IntegerField
from wtforms import widgets
from wtforms.validators import DataRequired, NumberRange, Optional, ValidationError
from bson import ObjectId
from app_core import json_data, category_data
from helpers.form_helpers import wtforms_validate_name
from helpers.tech_helpers import whole_tech_cost
import json
from copy import deepcopy
from calculations.field_calculations import calculate_all_fields

class IntegerField(_IntegerField):
    """IntegerField that can read back a whole number stored as a decimal: 6.0
    is put in the box as "6.0", which WTForms rejects, leaving None — so
    saving the page untouched recorded "6.0 -> None"."""

    def process_formdata(self, valuelist):
        if valuelist:
            try:
                number = float(valuelist[0])
                if number.is_integer():
                    valuelist = [str(int(number))]
            except (TypeError, ValueError):
                pass
        super().process_formdata(valuelist)


class FormGenerator:
    """Singleton class to manage form generation and caching"""
    def __init__(self):
        self.form_cache = {}
        
    def get_form(self, data_type, schema, item=None, formdata=None):
        """Gets or creates a form instance"""
        if data_type == "nations":
            job_details = {}
            land_unit_details = {}
            naval_unit_details = {}
            support_unit_details = {}
            if item:
                job_details = item.get("job_details", {})
                land_unit_details = item.get("land_unit_details", {})
                naval_unit_details = item.get("naval_unit_details", {})
                support_unit_details = item.get("support_unit_details", {})
            return NationForm.create_form(schema, item, formdata, job_details, land_unit_details, naval_unit_details, support_unit_details)

        elif data_type == "jobs":
            job_details = {}
            if item:
                job_details = item.get("job_details", {})
            return JobForm.create_form(schema, item, formdata, job_details)

        elif data_type == "new_character":
            return NewCharacterForm.create_form(schema, item, formdata)

        elif data_type == "diseases":
            return DiseaseForm.create_form(schema, item, formdata)

        return DynamicSchemaForm.create_form(schema, item, formdata)

class ResourceStorageDict(Form):
    """Form for handling resource storage as a dictionary"""
    
    class Meta:
        csrf = False
    
    @classmethod
    def create_form_class(cls):
        all_resources = (
            json_data.get("general_resources", [])
            + json_data.get("unique_resources", [])
            + json_data.get("luxury_resources", [])
        )
        for resource in all_resources:
            field = IntegerField(resource["name"], default=0)
            setattr(cls, resource["key"], field)
        return cls

    def load_form_from_item(self, item, schema):
        if item:
            all_resources = (
                json_data.get("general_resources", [])
                + json_data.get("unique_resources", [])
                + json_data.get("luxury_resources", [])
            )
            for resource in all_resources:
                resource_field = getattr(self, resource["key"], None)
                if resource_field is not None:
                    resource_field.data = int(item.get(resource["key"], 0))


class LuxuryQuantityDict(Form):
    """Form for a Luxury market's luxury quantities: one whole-number box
    per luxury resource, like ResourceStorageDict."""

    class Meta:
        csrf = False

    @classmethod
    def create_form_class(cls):
        for resource in json_data.get("luxury_resources", []):
            field = IntegerField(resource["name"], validators=[NumberRange(min=0)], default=0)
            setattr(cls, resource["key"], field)
        return cls

    def load_form_from_item(self, item, schema):
        for resource in json_data.get("luxury_resources", []):
            resource_field = getattr(self, resource["key"], None)
            if resource_field is not None:
                resource_field.data = int((item or {}).get(resource["key"], 0) or 0)


class TerritoryTerrainDict(Form):
    """Form for handling territory terrain as a dictionary"""
    
    class Meta:
        csrf = False
    
    @classmethod
    def create_form_class(cls):
        terrains = json_data.get("terrains", {})
        for terrain, details in terrains.items():
            field = IntegerField(details["display_name"], validators=[NumberRange(min=0)], default=0)
            setattr(cls, terrain, field)
        
        return cls

    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""
        if not item:
            return
        for field_name, field in self._fields.items():
                if isinstance(field, SelectField) and field.data:
                    field.data = str(field.data)
                    
                # Handle nested data structures
                if field_name in item:
                    field_value = item[field_name]
                    
                    if isinstance(field_value, ObjectId):
                        field.data = str(field_value)
                    elif isinstance(field, FieldList):
                        # Clear existing entries
                        while len(field.entries) > 0:
                            field.pop_entry()
                            
                        # Add new entries from the data
                        for value in field_value:
                            if isinstance(value, dict):
                                # For object arrays
                                field.append_entry(value)
                            elif isinstance(value, ObjectId):
                                # For linked object arrays
                                field.append_entry(str(value))
                            else:
                                # For simple value arrays
                                field.append_entry(value)
                    elif isinstance(field, FormField):
                        field.load_form_from_item(field_value, schema)
                    else:
                        
                        field.data = field_value

class NodeDict(Form):
    """Form for handling nodes as a dictionary"""
    
    class Meta:
        csrf = False
    
    @classmethod
    def create_form_class(cls):
        nodes = json_data.get("general_resources", []) + json_data.get("unique_resources", [])
        for node in nodes:
            field = IntegerField(node["name"], validators=[NumberRange(min=0)], default=0)
            setattr(cls, node["key"], field)
        
        return cls

    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""
        if not item:
            return
        for field_name, field in self._fields.items():
                if isinstance(field, SelectField) and field.data:
                    field.data = str(field.data)
                    
                # Handle nested data structures
                if field_name in item:
                    field_value = item[field_name]
                    
                    if isinstance(field_value, ObjectId):
                        field.data = str(field_value)
                    elif isinstance(field, FieldList):
                        # Clear existing entries
                        while len(field.entries) > 0:
                            field.pop_entry()
                            
                        # Add new entries from the data
                        for value in field_value:
                            if isinstance(value, dict):
                                # For object arrays
                                field.append_entry(value)
                            elif isinstance(value, ObjectId):
                                # For linked object arrays
                                field.append_entry(str(value))
                            else:
                                # For simple value arrays
                                field.append_entry(value)
                    elif isinstance(field, FormField):
                        field.load_form_from_item(field_value, schema)
                    else:
                        
                        field.data = field_value

class JobAssignmentDict(Form):
    """Form for handling job assignment as a dictionary"""
    
    class Meta:
        csrf = False

    @classmethod
    def create_form_class(cls, job_details):
        for job, details in job_details.items():
            # Forced disease jobs are display-only: never create an editable
            # field for them, or their counts would be persisted into
            # nation["jobs"] on save.
            if isinstance(details, dict) and details.get("disease"):
                continue
            field = IntegerField(job, validators=[NumberRange(min=0)], default=0)
            setattr(cls, job, field)

        return cls
    
    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""

        if not item:
            return

        for field_name, field in self._fields.items():
                if isinstance(field, SelectField) and field.data:
                    field.data = str(field.data)
                    
                # Handle nested data structures
                if field_name in item:
                    field_value = item[field_name]
                    
                    if isinstance(field_value, ObjectId):
                        field.data = str(field_value)
                    elif isinstance(field, FieldList):
                        # Clear existing entries
                        while len(field.entries) > 0:
                            field.pop_entry()
                            
                        # Add new entries from the data
                        for value in field_value:
                            if isinstance(value, dict):
                                # For object arrays
                                field.append_entry(value)
                            elif isinstance(value, ObjectId):
                                # For linked object arrays
                                field.append_entry(str(value))
                            else:
                                # For simple value arrays
                                field.append_entry(value)
                    elif isinstance(field, FormField):
                        field.load_form_from_item(field_value, schema)
                    else:
                        field.data = field_value

class LandUnitAssignmentDict(Form):
    """Form for handling Land Unit assignment as a dictionary"""
    
    class Meta:
        csrf = False

    @classmethod
    def create_form_class(cls, unit_details):
        for unit in unit_details.keys():
            field = IntegerField(unit, validators=[NumberRange(min=0)], default=0)
            setattr(cls, unit, field)
        
        return cls
    
    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""

        if not item:
            return

        for unit_key, unit_val in item.items():
            unit_field = getattr(self, unit_key, None)
            if unit_field:
                unit_field.data = unit_val


class NavalUnitAssignmentDict(Form):
    """Form for handling Naval Unit assignment as a dictionary"""
    
    class Meta:
        csrf = False

    @classmethod
    def create_form_class(cls, unit_details):
        for unit in unit_details.keys():
            field = IntegerField(unit, validators=[NumberRange(min=0)], default=0)
            setattr(cls, unit, field)
        
        return cls
    
    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""

        if not item:
            return

        for unit_key, unit_val in item.items():
            unit_field = getattr(self, unit_key, None)
            if unit_field:
                unit_field.data = unit_val

class SupportUnitAssignmentDict(Form):
    """Form for handling Support Unit assignment as a dictionary"""

    class Meta:
        csrf = False

    @classmethod
    def create_form_class(cls, unit_details):
        for unit in unit_details.keys():
            field = IntegerField(unit, validators=[NumberRange(min=0)], default=0)
            setattr(cls, unit, field)

        return cls

    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""

        if not item:
            return

        for unit_key, unit_val in item.items():
            unit_field = getattr(self, unit_key, None)
            if unit_field:
                unit_field.data = unit_val


class ModifierForm(Form):
    """Form for handling nation/character modifiers as a dictionary"""

    item_id = HiddenField('_id')
    # Legacy pre-modifier_type format stored a bare {"field": "cunning", ...}
    # shape (no modifier_type/scope at all) — this exists purely so the
    # modifier_table macro's used_keys fallback loop can reference/clear it
    # without crashing on old-format entries; nothing new is meant to write it.
    field = HiddenField("Legacy Field")
    modifier_type = StringField("Modifier Type")
    scaling = StringField("Scaling")
    scaling_x = FloatField("Scaling X", validators=[Optional()])
    scaling_extra = StringField("Scaling Extra")
    scope = StringField("Scope")
    resource = StringField("Resource")
    resource_from = StringField("From Resource")
    resource_to = StringField("To Resource")
    job = StringField("Job")
    attribute = StringField("Attribute")
    unit_category = StringField("Unit Category")
    unit_stat = StringField("Unit Stat")
    tier = StringField("Tier")
    tech_category = StringField("Tech Category")
    build_type = StringField("Applies To")
    terrain = StringField("Terrain")
    node_resource = StringField("Node Resource")
    terrain_as = StringField("Terrain As")
    target_type = StringField("Target Type")
    target_value = StringField("Target Value")
    unit_name = StringField("Unit Name")
    district_key = StringField("District Key")
    district_category = StringField("District Category")
    city = StringField("City")
    value = FloatField("Value", default=1)
    max_value = FloatField("Max Value", validators=[Optional()])
    duration = IntegerField("Duration", validators=[NumberRange()], default=-1)
    # No DataRequired: system/tick-generated modifiers legitimately have empty
    # sources, and the rendered `required` attribute silently blocks submission
    # of the whole edit form when such a modifier sits in a collapsed section
    # (the browser can't focus the hidden field to show its validation bubble).
    source = StringField("Source")
    condition_scaling = StringField("Condition Scaling")
    condition_scaling_x = FloatField("Condition Scaling X", validators=[Optional()])
    condition_scaling_extra = StringField("Condition Scaling Extra")
    condition_operator = StringField("Condition Operator")
    condition_value = FloatField("Condition Value", validators=[Optional()])

    class Meta:
        csrf = False

    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""

        if not item:
            return

        for field_name, field in self._fields.items():
                if isinstance(field, SelectField) and field.data:
                    field.data = str(field.data)

                # Handle nested data structures
                if field_name in item:
                    field_value = item[field_name]

                    if isinstance(field_value, ObjectId):
                        field.data = str(field_value)
                    elif isinstance(field, FieldList):
                        # Clear existing entries
                        while len(field.entries) > 0:
                            field.pop_entry()

                        # Add new entries from the data
                        for value in field_value:
                            if isinstance(value, dict):
                                # For object arrays
                                field.append_entry(value)
                            elif isinstance(value, ObjectId):
                                # For linked object arrays
                                field.append_entry(str(value))
                            else:
                                # For simple value arrays
                                field.append_entry(value)
                    elif isinstance(field, FormField):
                        field.load_form_from_item(field_value, schema)
                    else:
                        field.data = field_value

        # Backwards compat: if stored with old 'field' or 'key' but no 'modifier_type', map it
        if 'modifier_type' not in item or not item.get('modifier_type'):
            legacy_field = item.get('field', item.get('key', ''))
            if legacy_field:
                self._fields['modifier_type'].data = legacy_field

        # Map _id from DB doc to item_id field (WTForms cannot register field
        # names that start with '_', so we expose it as item_id instead).
        if '_id' in item:
            self._fields['item_id'].data = str(item['_id'])

class ProgressQuestForm(Form):
    """Form for handling progress quests as a dictionary"""

    item_id = HiddenField('_id')
    quest_name = StringField("Quest Name", validators=[DataRequired()])
    bonus_progress_per_tick = IntegerField("Bonus Progress Per Tick", validators=[NumberRange()], default=0)
    current_progress = IntegerField("Current Progress", validators=[NumberRange()], default=0)
    required_progress = IntegerField("Required Progress", validators=[NumberRange()], default=0)
    link = StringField("Link", validators=[DataRequired()])
    slot = SelectField("Slot", choices=[], default="no_slot")

    class Meta:
        csrf = False

    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""

        if not item:
            return

        for field_name, field in self._fields.items():
                if isinstance(field, SelectField) and field.data:
                    field.data = str(field.data)

                # Handle nested data structures
                if field_name in item:
                    field_value = item[field_name]

                    if isinstance(field_value, ObjectId):
                        field.data = str(field_value)
                    elif isinstance(field, FieldList):
                        # Clear existing entries
                        while len(field.entries) > 0:
                            field.pop_entry()

                        # Add new entries from the data
                        for value in field_value:
                            if isinstance(value, dict):
                                # For object arrays
                                field.append_entry(value)
                            elif isinstance(value, ObjectId):
                                # For linked object arrays
                                field.append_entry(str(value))
                            else:
                                # For simple value arrays
                                field.append_entry(value)
                    elif isinstance(field, FormField):
                        field.load_form_from_item(field_value, schema)
                    else:
                        field.data = field_value

        # Map _id from DB doc to item_id field (WTForms cannot register field
        # names that start with '_', so we expose it as item_id instead).
        if '_id' in item:
            self._fields['item_id'].data = str(item['_id'])


class KeyValueEffectForm(Form):
    """A single key/value effect entry (resource or modifier key + amount)."""

    item_id = HiddenField('_id')
    key = StringField("Key")
    value = FloatField("Value", validators=[Optional()], default=0)

    class Meta:
        csrf = False


class DiseaseStageForm(Form):
    """One escalation stage of a disease."""

    item_id = HiddenField('_id')
    stage_name = StringField("Stage Name")
    threshold_pct = FloatField("Infected % Threshold", validators=[Optional()], default=0)
    job_type_override = StringField("Job Override Name")
    job_production_override = FieldList(FormField(KeyValueEffectForm), min_entries=0)
    job_upkeep_override = FieldList(FormField(KeyValueEffectForm), min_entries=0)
    nation_modifiers = FieldList(FormField(KeyValueEffectForm), min_entries=0)
    trigger_civil_war = BooleanField("Trigger Civil War on Entry")
    halts_spread = BooleanField("Halts Normal Spread")

    class Meta:
        csrf = False


class SharedQuestForm(Form):
    """A nation's opt-in contribution to a shared (disease cure) progress quest."""

    item_id = HiddenField('_id')
    disease = SelectField("Disease", choices=[])
    slot = SelectField("Slot", choices=[], default="no_slot")
    bonus_progress_per_tick = IntegerField("Bonus Progress Per Tick", validators=[NumberRange()], default=0)
    link = StringField("Link", validators=[Optional()])

    class Meta:
        csrf = False


class DistrictDict(Form):
    """Form for handling each district as a dictionary"""

    item_id = HiddenField('_id')
    type = SelectField("District Type", choices=[("", "None")], default="")
    def_key = HiddenField('def_key')
    node = HiddenField('node', default="")
    upgrades = HiddenField('upgrades', default='[]')
    # Mirrors `upgrades` as it was when the page was rendered, so the route
    # can tell a deliberate checkbox toggle (differs from this snapshot) apart
    # from a stale/unrelated edit (matches this snapshot) without guessing
    # from the live DB value alone. Never persisted — stripped before save.
    upgrades_snapshot = HiddenField('upgrades_snapshot', default='[]')
    # Unit names picked for a Bastion (see BASTION_UNIT_FIELDS). The page draws
    # the dropdowns itself, and only for Bastions.
    unit_slot_1 = StringField("Unit 1", default="")
    unit_slot_2 = StringField("Unit 2", default="")
    unit_slot_3 = StringField("Unit 3", default="")

    class Meta:
        csrf = False

    def populate_linked_fields(self, type_options=[]):
        """Populates all linked fields with their options"""
        self.type.choices = []
        for type in type_options:
            self.type.choices.append(type)
    
    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""

        if not item:
            return

        for field_name, field in self._fields.items():
                if isinstance(field, SelectField) and field.data:
                    field.data = str(field.data)

                # Handle nested data structures
                if field_name in item:
                    field_value = item[field_name]

                    if isinstance(field_value, ObjectId):
                        field.data = str(field_value)
                    elif isinstance(field, FieldList):
                        # Clear existing entries
                        while len(field.entries) > 0:
                            field.pop_entry()

                        # Add new entries from the data
                        for value in field_value:
                            if isinstance(value, dict):
                                # For object arrays
                                field.append_entry(value)
                            elif isinstance(value, ObjectId):
                                # For linked object arrays
                                field.append_entry(str(value))
                            else:
                                # For simple value arrays
                                field.append_entry(value)
                    elif isinstance(field, FormField):
                        field.load_form_from_item(field_value, schema)
                    elif field_name == 'upgrades' and isinstance(field_value, list):
                        field.data = json.dumps(field_value)
                    else:
                        field.data = field_value

        # Map _id from DB doc to item_id field (WTForms cannot register field
        # names that start with '_', so we expose it as item_id instead).
        if '_id' in item:
            self._fields['item_id'].data = str(item['_id'])

        # Snapshot `upgrades` exactly as rendered (see field comment above).
        self._fields['upgrades_snapshot'].data = self._fields['upgrades'].data

class CityDict(Form):
    """Form for handling each City as a dictionary"""

    item_id = HiddenField('_id')
    name = StringField("City Name")
    type = SelectField("City Type")
    node = HiddenField('node', default="")
    wall = SelectField("Wall Type")

    class Meta:
        csrf = False

    def populate_linked_fields(self, type_options=[], wall_options=[]):
        """Populates all linked fields with their options"""
        self.type.choices = []
        self.wall.choices = []
        for type in type_options:
            self.type.choices.append(type)
        for wall in wall_options:
            self.wall.choices.append(wall)

    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""

        if not item:
            return

        for field_name, field in self._fields.items():
                if isinstance(field, SelectField) and field.data:
                    field.data = str(field.data)

                # Handle nested data structures
                if field_name in item:
                    field_value = item[field_name]

                    if isinstance(field_value, ObjectId):
                        field.data = str(field_value)
                    elif isinstance(field, FieldList):
                        # Clear existing entries
                        while len(field.entries) > 0:
                            field.pop_entry()

                        # Add new entries from the data
                        for value in field_value:
                            if isinstance(value, dict):
                                # For object arrays
                                field.append_entry(value)
                            elif isinstance(value, ObjectId):
                                # For linked object arrays
                                field.append_entry(str(value))
                            else:
                                # For simple value arrays
                                field.append_entry(value)
                    elif isinstance(field, FormField):
                        field.load_form_from_item(field_value, schema)
                    else:
                        field.data = field_value

        # Map _id from DB doc to item_id field (WTForms cannot register field
        # names that start with '_', so we expose it as item_id instead).
        if '_id' in item:
            self._fields['item_id'].data = str(item['_id'])

class ExternalModifierForm(Form):
    """Generic form for handling non-nation modifiers based on schema"""
    class Meta:
        csrf = False

    item_id = HiddenField('_id')
    type = SelectField("Type", choices=[("nation", "nation"), ("character", "character")])
    modifier = StringField("Modifier", validators=[])
    value = FloatField("Value")

class IndividualTechDict(Form):
    """Form for handling individual tech investments"""

    class Meta:
        csrf = False

    investing = IntegerField("Investing", default=0)
    cost = IntegerField("Cost", default=0)
    researched = BooleanField("Researched", default=False)
    cost_manually_set = BooleanField("Cost Manually Set", default=False)

    def initialize_cost(self, nation, name):
        tech_def = json_data.get("tech", {}).get(name, {})
        base_cost = tech_def.get("cost", 0)
        category = (tech_def.get("type") or "").lower()
        cat_modifier = (nation.get("technology_category_cost_modifiers", {}) or {}).get(category, 0)
        self.cost.data = base_cost + nation.get("technology_cost_modifier", 0) + cat_modifier
        min_cost = (base_cost + 1) // 2
        self.cost.data = whole_tech_cost(max(self.cost.data, nation.get("technology_cost_minimum", 0), min_cost))

    def load_form_from_item(self, name, item, schema):
        """Loads form data from a database item"""
        if item:
            self.investing.data = item.get("investing", 0)
            base_cost = json_data.get("tech", {}).get(name, {}).get("cost", 0)
            # item.get("cost", base_cost) only falls back when the key is
            # ABSENT — a stored `cost: None` (e.g. a "Cost Manually Set"
            # submission with an empty cost field, which _update_tech_costs
            # then permanently exempts from recalculation) still comes back
            # as None and crashes the max() comparison below.
            stored_cost = item.get("cost")
            if stored_cost is None:
                stored_cost = base_cost
            if base_cost > 0:
                stored_cost = max(stored_cost, (base_cost + 1) // 2)
            self.cost.data = stored_cost
            self.researched.data = item.get("researched", False)
            self.cost_manually_set.data = item.get("cost_manually_set", False)

class OverallTechDict(Form):
    """Form for handling nation tech"""
    
    class Meta:
        csrf = False
    
    @classmethod
    def create_form_class(cls):
        for tech_id, tech_data in json_data.get("tech", {}).items():
            setattr(cls, tech_id, FormField(IndividualTechDict))
        return cls
    
    def load_form_from_item(self, nation, schema):
        """Load tech data from nation's techs.

        `nation` may be falsy (None/{}) for a brand-new nation that doesn't
        exist yet — initialize_cost below must still run in that case (with
        no modifiers, i.e. each tech's plain base cost) rather than being
        skipped. Skipping it left every tech's `cost` field at its raw
        WTForms default of 0, which was then submitted and saved verbatim
        as the new nation's permanent tech cost — making every tech
        "free" (invested 0 >= cost 0) and causing ALL of them to complete
        simultaneously, each with its own windfall roll, the first time a
        real tick ran on that nation.
        """
        nation = nation or {}

        techs = nation.get("technologies", None)

        if not (techs and isinstance(techs, dict)):
            techs = {"political_philosophy": {"researched": True}}

        for tech_id, tech_data in json_data.get("tech", {}).items():
            field = getattr(self, tech_id, None)
            if field:
                field.initialize_cost(nation, tech_id)

        for tech_id, tech_data in techs.items():
            field = getattr(self, tech_id, None)
            if field:
                field.load_form_from_item(tech_id, tech_data, schema)
    
    def to_json(self):
        """Convert form data to JSON-serializable format for JavaScript"""
        return wtform_to_json(self)

class BaseSchemaForm(FlaskForm):
    """Base form class with common functionality"""
    reason = TextAreaField("Reason")
    submit = SubmitField("Save")
    
    def __init__(self, *args, **kwargs):
        self._schema = kwargs.pop('schema', None)
        super().__init__(*args, **kwargs)
    
    def validate_progress_quests(self, field):
        """Validate progress quest slot assignments"""
        if not hasattr(self, 'progress_quests'):
            return
            
        # Get available slots for this entity
        nation_data = {}
        for field_name, form_field in self._fields.items():
            if hasattr(form_field, 'data') and form_field.data is not None:
                nation_data[field_name] = form_field.data
        
        # Use the schema passed to the form
        schema = self._schema
        if not schema:
            # Fallback to the old method if schema wasn't passed
            from helpers.data_helpers import get_data_on_category
            schema, _ = get_data_on_category("nations")
        
        # Check if this is a nation or another entity type
        entity_type = schema.get("title", "").lower()
        if entity_type != "nations":
            # Non-nation entities: same per-tier validation as nations
            # (minus centralization-law bucketing), since progress_slots
            # modifiers can grant any of the 0-4 tiers, not just tier 1.
            available_slot_options = self.get_available_slots(nation_data, schema)
            valid_slot_values = [slot[0] for slot in available_slot_options]

            # Update slot choices
            for quest in self.progress_quests:
                if hasattr(quest, 'slot'):
                    quest.slot.choices = available_slot_options

            # Count used slots by type
            slot_usage = {}
            for quest in self.progress_quests:
                if hasattr(quest, 'slot') and quest.slot.data:
                    slot_type = quest.slot.data

                    # Check if slot type is valid
                    if slot_type not in valid_slot_values:
                        slot_name = slot_type.replace("_", " ").title()
                        raise ValidationError(f"Invalid slot type '{slot_name}' for this entity type.")

                    if slot_type != "no_slot" and not slot_type.endswith("_spell_slot"):
                        slot_usage[slot_type] = slot_usage.get(slot_type, 0) + 1

            slot_counts = self._get_calculated_entity_slots(nation_data, schema)
            for slot_type, used_count in slot_usage.items():
                slot_key = slot_type.replace("_slot", "_slots")
                available_count = slot_counts.get(slot_key, 0)
                if used_count > available_count:
                    slot_name = slot_type.replace("_", " ").title()
                    raise ValidationError(f"Too many quests assigned to {slot_name}. Available: {available_count}, Used: {used_count}")
            return
        
        # Nation-specific validation
        available_slot_options = self.get_available_slots(nation_data, schema)
        valid_slot_values = [slot[0] for slot in available_slot_options]
        
        # Update slot choices for all progress quest fields
        for quest in self.progress_quests:
            if hasattr(quest, 'slot'):
                quest.slot.choices = available_slot_options
        
        # Get centralization law modifiers for slot limits
        centralization_law = nation_data.get("centralization_law", "Standard")
        centralization_modifiers = schema.get("properties", {}).get("centralization_law", {}).get("laws", {}).get(centralization_law, {})
        
        # Count used slots by type
        slot_usage = {}
        for quest in self.progress_quests:
            if hasattr(quest, 'slot') and quest.slot.data:
                slot_type = quest.slot.data
                
                # Check if slot type is valid
                if slot_type not in valid_slot_values:
                    slot_name = slot_type.replace("_", " ").title()
                    raise ValidationError(f"Invalid slot type '{slot_name}' for current centralization law.")
                
                if slot_type != "no_slot" and not slot_type.endswith("_spell_slot"):
                    slot_usage[slot_type] = slot_usage.get(slot_type, 0) + 1
        
        slot_counts = self.get_slot_dict(nation_data, schema)

        # Validate against limits using the schema data
        for slot_type, used_count in slot_usage.items():
            slot_key = slot_type.replace("_slot", "_slots")
            available_count = slot_counts.get(slot_key, 0)
            if used_count > available_count:
                slot_name = slot_type.replace("_", " ").title()
                raise ValidationError(f"Too many quests assigned to {slot_name}. Available: {available_count}, Used: {used_count}")

    def _resolve_nation_for_slots(self, nation):
        """Return the DB nation when available so slot calculations see all modifiers."""
        nation_name = nation.get("name", "")
        if nation_name:
            try:
                from app_core import mongo
                db_nation = mongo.db.nations.find_one({"name": nation_name})
                if db_nation:
                    return db_nation
            except Exception:
                pass
        return nation

    def _category_for_schema(self, schema):
        """Find the category_data key (e.g. 'merchants') whose schema this is."""
        for category, info in category_data.items():
            if info.get("schema") is schema:
                return category
        return None

    def _resolve_entity_for_slots(self, entity, schema):
        """Return the DB-stored entity (merchant/mercenary/character/...)
        when available, so slot calculations see modifier-driven
        progress_slots fields rather than incomplete form data — mirrors
        _resolve_nation_for_slots but for non-nation categories."""
        entity_name = entity.get("name", "") if entity else ""
        if entity_name:
            try:
                category = self._category_for_schema(schema)
                if category:
                    db_entity = category_data[category]["database"].find_one({"name": entity_name})
                    if db_entity:
                        return db_entity
            except Exception:
                pass
        return entity or {}

    def _get_calculated_entity_slots(self, entity, schema):
        """Resolve a non-nation entity's actual 0-4 progress slot counts.
        Prefers its last-saved calculated fields (DB lookup, since
        progress_slots is a calculated field and never present on the
        submitted form data); falls back to a fresh calculate_all_fields
        pass, and finally the schema's base_value for a brand-new,
        never-saved entity."""
        resolved = self._resolve_entity_for_slots(entity, schema)
        _slot_keys = [f"{n}_progress_slots" for n in range(5)]
        if any(k in resolved for k in _slot_keys):
            calculated = resolved
        elif resolved:
            category = self._category_for_schema(schema)
            target_type = category_data[category]["singularName"].lower() if category else ""
            calculated = calculate_all_fields(resolved, schema, target_type) if target_type else {}
        else:
            calculated = {}
        schema_props = schema.get("properties", {})
        return {
            k: calculated.get(k, schema_props.get(k, {}).get("base_value", 0))
            for k in _slot_keys
        }

    def get_available_slots(self, nation, schema):
        """Get available slot options based on nation's centralization law and modifiers"""

        # Check if this is actually a nation or another entity type
        entity_type = schema.get("title", "").lower()
        if entity_type != "nations":
            # Non-nation entities (characters, merchants, mercenaries) have
            # their own flat 0-4_progress_slots calculated fields, same as
            # nations, just without the centralization-law bucketing only
            # nations use.
            slot_counts = self._get_calculated_entity_slots(nation, schema)
            available_slots = [("no_slot", "No Slot")]
            for n in range(5):
                slot_count = slot_counts.get(f"{n}_progress_slots", 0)
                if slot_count and slot_count > 0:
                    available_slots.append((f"{n}_progress_slot", f"{n} Progress Slot"))
            available_slots.extend([
                ("tier_1_spell_slot", "Tier 1 Spell Slot"),
                ("tier_2_spell_slot", "Tier 2 Spell Slot"),
                ("tier_3_spell_slot", "Tier 3 Spell Slot"),
            ])
            return available_slots

        # Always use the DB nation — form-derived data excludes external modifiers
        # (wonders, rulers). The DB nation already stores calculated slot fields
        # from the last save; only fall back to calculate_all_fields if missing.
        nation = self._resolve_nation_for_slots(nation)

        _slot_keys = ["0_progress_slots", "1_progress_slots", "2_progress_slots",
                      "3_progress_slots", "4_progress_slots"]
        if any(k in nation for k in _slot_keys):
            calculated_nation = nation
        else:
            calculated_nation = calculate_all_fields(nation, schema, "nation")

        # Build available slots
        available_slots = [("no_slot", "No Slot")]

        slot_types = [
            ("0_progress_slots", "0 Progress Slot"),
            ("1_progress_slots", "1 Progress Slot"),
            ("2_progress_slots", "2 Progress Slot"),
            ("3_progress_slots", "3 Progress Slot"),
            ("4_progress_slots", "4 Progress Slot")
        ]

        for slot_key, slot_name in slot_types:
            slot_count = calculated_nation.get(slot_key, 0)
            if slot_count > 0:
                available_slots.append((slot_key.replace("_slots", "_slot"), slot_name))
        
        # Always add spell slots
        available_slots.extend([
            ("tier_1_spell_slot", "Tier 1 Spell Slot"),
            ("tier_2_spell_slot", "Tier 2 Spell Slot"),
            ("tier_3_spell_slot", "Tier 3 Spell Slot")
        ])
        
        return available_slots

    def get_slot_dict(self, nation, schema):
        """Get a dictionary of available slots for the nation"""
        nation = self._resolve_nation_for_slots(nation)
        calculated_nation = calculate_all_fields(nation, schema, "nation")
        slot_dict = {}
        for slot_key, slot_count in calculated_nation.items():
            if slot_key.endswith("_slots"):
                slot_dict[slot_key] = slot_count
        return slot_dict


    def populate_select_field(self, field_name, field, schema, dropdown_options):
        """Populates a select field with options"""

        field_schema = schema.get("properties", {}).get(field_name, {})
        none_result = field_schema.get("noneResult", "None")
        default_options = deepcopy(field_schema.get("default_options", []))

        if field_name == "owner": #For artifacts
            regions = category_data["regions"]["database"].find({}, {"name": 1}).sort("name", 1)
            for region in regions:
                default_options.append("Lost in " + region["name"])
        
        choices = [("", none_result)] + [(option, option) for option in default_options]
        if field_name == "districts":
            choices += [(district, json_data["mercenary_districts"][district]["display_name"]) for district in json_data["mercenary_districts"]]
        
        elif field_name == "positive_titles":
            choices += [(title, json_data["positive_titles"][title]["display_name"]) for title in json_data["positive_titles"]]
            try:
                for t in mongo.db.titles.find({"type": "positive"}, {"name": 1, "display_name": 1, "_id": 0}):
                    if t.get("name") and t["name"] not in json_data.get("positive_titles", {}):
                        choices.append((t["name"], t.get("display_name", t["name"])))
            except Exception:
                pass

        elif field_name == "negative_titles":
            choices += [(title, json_data["negative_titles"][title]["display_name"]) for title in json_data["negative_titles"]]
            try:
                for t in mongo.db.titles.find({"type": "negative"}, {"name": 1, "display_name": 1, "_id": 0}):
                    if t.get("name") and t["name"] not in json_data.get("negative_titles", {}):
                        choices.append((t["name"], t.get("display_name", t["name"])))
            except Exception:
                pass
        
        elif field_name == "land_units" or field_name == "naval_units":
            # Support units are unit_type "Land"/"Naval" with a support:True
            # sub-flag, not a distinct category — they're listed alongside
            # regular units in the same dropdown, not filtered out.
            unit_type = "Land" if field_name == "land_units" else "Naval"
            units_list = list(category_data["units"]["database"].find(
                {"unit_type": unit_type, "unit_class": {"$ne": "Ruler Unit"}},
                {"name": 1, "era": 1}
            ).sort("name", 1))
            name_eras = {}
            for u in units_list:
                n = u.get("name", "")
                if n:
                    name_eras.setdefault(n, set()).add(u.get("era", ""))
            multi_era_names = {n for n, eras in name_eras.items() if len(eras) > 1}
            for u in units_list:
                n = u.get("name", "")
                if not n:
                    continue
                era = u.get("era", "")
                key = f"{era} {n}" if n in multi_era_names and era else n
                choices.append((key, key))
        
        elif field_name in dropdown_options:
            for option in dropdown_options[field_name]:
                name = ""
                if "name" in dropdown_options[field_name][0]:
                    name = option["name"]
                elif "display_name" in dropdown_options[field_name][0]:
                    name = option["display_name"]
                else:
                    name = option["_id"]
                choices += [(str(option["_id"]), name)]
        
        if isinstance(field, FieldList):
            if hasattr(field, "unbound_field"):
                if hasattr(field.unbound_field, "kwargs"):
                    field.unbound_field.kwargs["choices"] = choices
                if hasattr(field.unbound_field, "choices"):
                    field.unbound_field.choices = choices
            for entry in field.entries:
                if hasattr(entry, "choices"):
                    entry.choices = choices
            return

        if not isinstance(field, SelectField):
            return

        field.choices = choices

    def populate_linked_fields(self, schema, dropdown_options, item=None):
        """Populates all linked fields with their options"""
        for field_name, field_schema in schema.get("properties", {}).items():
            if field_schema.get("collections") and field_name in self._fields:
                field = getattr(self, field_name)
                if field:
                    self.populate_select_field(field_name, self[field_name], schema, dropdown_options)
            elif field_schema.get("bsonType") == "array" and (field_schema.get("items", {}).get("bsonType") == "json_district_enum" or field_schema.get("items", {}).get("bsonType") == "json_unit_enum" or field_schema.get("items", {}).get("bsonType") == "db_unit_enum"):
                field = getattr(self, field_name)
                if field.entries:
                    for entry in field.entries:
                        self.populate_select_field(field_name, entry, schema, dropdown_options)
                else:
                    self.populate_select_field(field_name, field, schema, dropdown_options)
            elif field_schema.get("bsonType") == "json_resource_enum":
                resources = json_data.get("general_resources", []) + json_data.get("unique_resources", [])
                node_choices = [("", "None"), ("luxury", "Luxury")]
                for resource in resources:
                    node_choices.append((resource.get("key", resource), resource.get("name", resource)))
                field = getattr(self, field_name)
                field.choices = node_choices

        # Populate progress quest slots for ALL entity types
        if hasattr(self, 'progress_quests'):
            # Prefer the raw DB item — it already carries this entity's
            # last-calculated 0-4_progress_slots (a "calculated": true
            # field, so DynamicSchemaForm never turns it into a form field
            # at all — see create_form_class — meaning form-field data can
            # never reflect it). Fall back to form field data for a
            # brand-new item that has no DB record yet.
            entity_data = dict(item) if item else {}
            for field_name, field in self._fields.items():
                if hasattr(field, 'data') and field.data is not None and field_name not in entity_data:
                    entity_data[field_name] = field.data

            available_slots = self.get_available_slots(entity_data, schema)

            for quest_field in self.progress_quests:
                if hasattr(quest_field, 'slot'):
                    quest_field.slot.choices = available_slots
    
    def load_form_from_item(self, item, schema):
        """Loads form data from a database item with proper type conversion"""

        if not item:
            return

        for field_name, field in self._fields.items():
            if isinstance(field, SelectField) and field.data:
                field.data = str(field.data)
                
            # Handle nested data structures
            field_value = item.get(field_name, None)
            
            if isinstance(field_value, ObjectId):
                field.data = str(field_value)
            elif isinstance(field, FieldList):
                # Clear existing entries
                while len(field.entries) > 0:
                    field.pop_entry()
                
                if field_name == "districts":
                    districts = item.get("districts", [])
                    max_districts = schema.get("properties", {}).get(field_name, {}).get("max_length", 0)
                    if isinstance(max_districts, str):
                        max_districts = item.get(max_districts, 0)
                    
                    if len(districts) < max_districts:
                        districts.extend([""] * (max_districts - len(districts)))
                    
                    if len(districts) > max_districts:
                        districts = districts[:max_districts]

                    for district in districts:
                        if isinstance(district, dict) and '_id' in district:
                            district = dict(district)
                            district['item_id'] = str(district['_id'])
                        field.append_entry(district)
                
                elif field_name == "cities":
                    cities = item.get("cities", [])
                    max_cities = schema.get("properties", {}).get(field_name, {}).get("max_length", 0)
                    if isinstance(max_cities, str):
                        max_cities = int(item.get(max_cities, 0))
                    
                    if len(cities) < max_cities:
                        cities.extend([""] * (max_cities - len(cities)))
                    
                    if len(cities) > max_cities: #TODO: Add support for going over maximum cities
                        cities = cities[:max_cities]
                    
                    for cities in cities:
                        if isinstance(cities, dict) and '_id' in cities:
                            cities = dict(cities)
                            cities['item_id'] = str(cities['_id'])
                        field.append_entry(cities)
                
                elif field_name == "positive_titles":
                    titles = item.get("positive_titles", [])
                    max_titles = schema.get("properties", {}).get(field_name, {}).get("max_length", 0)
                    if isinstance(max_titles, str):
                        max_titles = int(item.get(max_titles, 0))

                    if len(titles) < max_titles:
                        titles.extend([""] * (max_titles - len(titles)))
                    
                    if len(titles) > max_titles:
                        titles = titles[:max_titles]
                    
                    for title in titles:
                        field.append_entry(title)
                
                elif field_name == "negative_titles":
                    titles = item.get("negative_titles", [])
                    for title in titles:
                        field.append_entry(title)
                    
                elif field_name == "land_units" or field_name == "naval_units":
                    units = item.get(field_name, [])
                    max_units = schema.get("properties", {}).get(field_name, {}).get("max_length", 0)
                    if isinstance(max_units, str):
                        max_units = item.get(max_units, 0)
                    
                    if len(units) < max_units:
                        units.extend([""] * (max_units - len(units)))
                    
                    for unit in units:
                        field.append_entry(unit)
                
                elif field_value is not None:
                    # Add new entries from the data
                    for value in field_value:
                        if isinstance(value, dict):
                            # For object arrays — inject item_id from _id so that
                            # sub-forms (which use item_id as WTForms can't register
                            # underscore-prefixed field names) are populated correctly.
                            entry_value = dict(value)
                            if '_id' in entry_value:
                                entry_value['item_id'] = str(entry_value['_id'])
                            field.append_entry(entry_value)
                        elif isinstance(value, ObjectId):
                            # For linked object arrays
                            field.append_entry(str(value))
                        else:
                            # For simple value arrays
                            field.append_entry(value)
            elif isinstance(field, FormField):
                if field_name == "technologies":
                    field.load_form_from_item(item, schema)
                else:
                    field.load_form_from_item(field_value, schema)
            else:
                # Type conversion based on field type
                try:
                    if isinstance(field, IntegerField) and not isinstance(field_value, int):
                        field.data = int(field_value)
                    elif isinstance(field, FloatField) and not isinstance(field_value, float):
                        field.data = float(field_value)
                    elif isinstance(field, BooleanField) and not isinstance(field_value, bool):
                        field.data = bool(field_value)
                    elif isinstance(field, StringField) and not isinstance(field_value, str):
                        field.data = str(field_value)
                    else:
                        field.data = field_value
                except (ValueError, TypeError):
                    # If conversion fails, use the original value
                    field.data = field_value

    def validate(self, extra_validators=None):
        """Override validate to update progress quest slot choices before validation"""
        # Update progress quest slot choices based on current form data
        if hasattr(self, 'progress_quests'):
            # Get current form data
            nation_data = {}
            for field_name, field in self._fields.items():
                if hasattr(field, 'data') and field.data is not None:
                    nation_data[field_name] = field.data
            
            # Use the schema passed to the form
            schema = self._schema
            if not schema:
                # Fallback to the old method if schema wasn't passed
                from helpers.data_helpers import get_data_on_category
                schema, _ = get_data_on_category("nations")
            
            available_slots = self.get_available_slots(nation_data, schema)

            for quest_field in self.progress_quests:
                if hasattr(quest_field, 'slot'):
                    quest_field.slot.choices = available_slots
        
        # Now run the normal validation
        return super().validate(extra_validators)

class DynamicSchemaForm(BaseSchemaForm):
    """Dynamic form generated from JSON schema"""
    
    @classmethod
    def create_form_class(cls, schema):
        """Creates a new form class with fields from schema"""
        form_class = type('GeneratedSchemaForm', (cls,), {})
        
        for field_name, field_schema in schema.get("properties", {}).items():
            if not field_schema.get("calculated", False):
                field = cls.create_field_from_schema(field_name, field_schema, schema)
                if field:
                    setattr(form_class, field_name, field)
                
        return form_class

    @classmethod
    def create_form(cls, schema, item=None, formdata=None):
        """Creates and populates a form instance"""
        form_class = cls.create_form_class(schema)
        
        if formdata:
            form = form_class(formdata=formdata, schema=schema)
        elif item:
            form = form_class(schema=schema)
            form.load_form_from_item(item, schema)
        else:
            form = form_class(schema=schema)
        
        return form

    @classmethod
    def create_field_from_schema(cls, field_name, field_schema, schema):
        """Creates a WTForms field based on schema definition"""
        field_type = field_schema.get("bsonType")
        required = field_name in schema.get("required", [])
        validators = [DataRequired()] if required else [Optional()]
        if field_name == "name":
            validators.append(wtforms_validate_name)

        field_args = {
            "label": field_schema.get("label", field_name),
            "description": field_schema.get("description", ""),
            "validators": validators,
            "default": field_schema.get("default")
        }

        if field_type == "string":
            if field_schema.get("long_text"):
                return TextAreaField(**field_args)
            return StringField(**field_args)
        
        elif field_type == "number":
            return IntegerField(**field_args)
        
        elif field_type == "boolean":
            return BooleanField(**field_args)
        
        elif field_type == "enum":
            field_args["choices"] = [(v, v) for v in field_schema.get("enum", [])]

            return SelectField(**field_args)
        
        elif field_type == "json_district_enum":
            field_args["choices"] = [("", "None")] + [(key, data.get("display_name", key))
                for key, data in json_data[field_schema["json_data"]].items()]
            return SelectField(**field_args)
        
        elif field_type == "json_unit_enum":
            units_list = list(category_data["units"]["database"].find(
                {"unit_class": {"$ne": "Ruler Unit"}},
                {"name": 1, "era": 1}
            ).sort("name", 1))
            name_eras = {}
            for u in units_list:
                n = u.get("name", "")
                if n:
                    name_eras.setdefault(n, set()).add(u.get("era", ""))
            multi_era_names = {n for n, eras in name_eras.items() if len(eras) > 1}
            unit_choices = []
            for u in units_list:
                n = u.get("name", "")
                if not n:
                    continue
                era = u.get("era", "")
                key = f"{era} {n}" if n in multi_era_names and era else n
                unit_choices.append((key, key))
            field_args["choices"] = [("", "None")] + unit_choices
            return SelectField(**field_args)
        
        elif field_type == "json_resource_enum":
            resources = json_data.get("general_resources", []) + json_data.get("unique_resources", [])
            node_choices = [("", "None"), ("luxury", "Luxury")]
            for resource in resources:
                node_choices.append((resource.get("key", resource), resource.get("name", resource)))
            field_args["choices"] = node_choices
            return SelectField(**field_args)
        
        elif field_type == "linked_object":
            field = SelectField(**field_args)
            field.none_result = field_schema.get("noneResult", "None")
            field.default_options = field_schema.get("default_options", [])
            return field
        
        elif field_type == "object":
            if field_name == "resource_storage":
                ResourceStorageDict.create_form_class()
                return FormField(ResourceStorageDict)
            if field_name == "market_luxury_quantities":
                LuxuryQuantityDict.create_form_class()
                return FormField(LuxuryQuantityDict)
        
        elif field_type == "array" and not field_schema.get("queryTargetAttribute"): # Hide arrays that are purely to display all objects with a certain variable linked to this object
            # Handle different types of arrays
            items_schema = field_schema.get("items", {})
            items_type = items_schema.get("bsonType")
            
            if field_name == "external_modifiers":
                return FieldList(FormField(ExternalModifierForm), min_entries=0)
            
            elif field_name == "modifiers":
                return FieldList(FormField(ModifierForm), min_entries=0)
            
            elif field_name == "progress_quests":
                return FieldList(FormField(ProgressQuestForm), min_entries=0)

            elif items_type == "string":
                # For simple string arrays
                return FieldList(StringField("Value"), min_entries=0)

            elif items_type == "enum":
                # For arrays of a fixed static enum (e.g. character strengths/
                # weaknesses) — distinct from json_district_enum/json_unit_enum/
                # db_unit_enum, which pull their choices from json_data/Mongo at
                # request time. Values are stored lowercase/raw; labels are
                # title-cased for display only.
                subfield = SelectField("Value", choices=[
                    (v, v.replace('_', ' ').title()) for v in items_schema.get("enum", [])
                ])
                return FieldList(subfield, min_entries=0)

            elif items_type == "json_district_enum":
                subfield = SelectField("Value")
                subfield.choices = [("", "None")] + [(key, data.get("display_name", key))
                    for key, data in json_data[items_schema["json_data"]].items()]
                
                return FieldList(subfield, min_entries=0)

            elif items_type == "json_unit_enum":
                subfield = SelectField("Value")

                combined_data = {}
                for file_name in items_schema["json_data"]:
                    combined_data.update(json_data[file_name])
                subfield.choices = [("", "None")] + [(key, data.get("display_name", key))
                for key, data in combined_data.items()]

                return FieldList(subfield, min_entries=0)

            elif items_type == "db_unit_enum":
                subfield = SelectField("Value", choices=[("", "None")])
                return FieldList(subfield, min_entries=0)
                
            elif items_type == "linked_object":
                # For arrays of linked objects
                # subfield = SelectField("Value")
                # subfield.none_result = items_schema.get("noneResult", "None")
                # subfield.default_options = items_schema.get("default_options", [])
                # return FieldList(subfield, min_entries=0)
                pass
                
            elif items_type == "object":
                # For arrays of objects, create a nested form
                class DynamicSubForm(FlaskForm):
                    class Meta:
                        csrf = False
                        
                # Add fields from the items schema
                for prop_name, prop_schema in items_schema.get("properties", {}).items():
                    field = cls.create_field_from_schema(prop_name, prop_schema, items_schema)
                    if field:
                        setattr(DynamicSubForm, prop_name, field)
                        
                return FieldList(FormField(DynamicSubForm), min_entries=0)
        
        return None

class NationForm(BaseSchemaForm):
    """Specialized form for nations"""
    # Basic fields
    name = StringField("Name", validators=[DataRequired(), wtforms_validate_name])
    region = SelectField("Region", choices=[])
    prestige = IntegerField("Prestige", validators=[NumberRange(min=0)], default=0)
    stability = SelectField("Stability", choices=[], default="Balanced")
    infamy = IntegerField("Infamy", validators=[NumberRange(min=0)], default=0)
    war_support = IntegerField("War Support", validators=[NumberRange(min=0, max=100)], default=100)
    temporary_karma = IntegerField("Temporary Karma", default=0)
    money = IntegerField("Money", default=0)
    
    # Demographics fields
    primary_race = SelectField("Primary Race", choices=[])
    primary_culture = SelectField("Primary Culture", choices=[])
    primary_religion = SelectField("Primary Religion", choices=[])
    
    # Vassalship fields
    overlord = SelectField("Overlord", choices=[])
    vassal_type = SelectField("Vassal Type", choices=[])
    compliance = SelectField("Compliance", choices=[])
    concessions = HiddenField("Concessions")
    
    # Lists
    districts = FieldList(FormField(DistrictDict), min_entries=0)
    imperial_district = FormField(DistrictDict)
    cities = FieldList(FormField(CityDict), min_entries=0)
    
    # Dark Ages Stance
    prosperity_role = SelectField(
        "Dark Ages Stance",
        choices=[("None", "None"), ("Savior", "Savior"), ("Ravager", "Ravager")],
        default="None",
    )

    # Misc fields
    origin = SelectField("Origin", choices=[])
    modifiers = FieldList(FormField(ModifierForm), min_entries=0)
    temperament = SelectField("Temperament", choices=[], default="Neutral")

    progress_quests = FieldList(FormField(ProgressQuestForm), min_entries=0)
    shared_quests = FieldList(FormField(SharedQuestForm), min_entries=0)
    disease_immunities = FieldList(SelectField("Disease", choices=[]), min_entries=0)

    notes = TextAreaField("Notes")
    rp_mod_notes = TextAreaField("RP Mod Notes")

    reason = TextAreaField("Reason")

    # Add dynamic law fields from schema
    @classmethod
    def create_form_class(cls, schema, job_details, land_unit_details, naval_unit_details, support_unit_details={}):
        """Creates a form class with additional fields from schema"""
        for field_name, field_schema in schema.get("properties", {}).items():
            if field_schema.get("bsonType") == "enum":
                choices = [(v, v) for v in field_schema.get("enum", [])]
                if hasattr(cls, field_name):
                    # Pre-defined fields like vassal_type/compliance have choices=[] — update them.
                    existing = getattr(cls, field_name)
                    if hasattr(existing, 'kwargs') and 'choices' in existing.kwargs:
                        existing.kwargs['choices'] = choices
                else:
                    field = SelectField(
                        field_schema.get("label", field_name),
                        choices=choices,
                        default=field_schema.get("default")
                    )
                    setattr(cls, field_name, field)

        ResourceStorageDict.create_form_class()
        cls.resource_storage = FormField(ResourceStorageDict)

        TerritoryTerrainDict.create_form_class()
        cls.territory_types = FormField(TerritoryTerrainDict)

        NodeDict.create_form_class()
        cls.nodes = FormField(NodeDict)

        JobAssignmentDict.create_form_class(job_details)
        cls.jobs = FormField(JobAssignmentDict)

        OverallTechDict.create_form_class()
        cls.technologies = FormField(OverallTechDict)

        LandUnitAssignmentDict.create_form_class(land_unit_details)
        cls.land_units = FormField(LandUnitAssignmentDict)
        NavalUnitAssignmentDict.create_form_class(naval_unit_details)
        cls.naval_units = FormField(NavalUnitAssignmentDict)
        SupportUnitAssignmentDict.create_form_class(support_unit_details)
        cls.support_units = FormField(SupportUnitAssignmentDict)

        return cls
    
    @classmethod
    def create_form(cls, schema, nation=None, formdata=None, job_details={}, land_unit_details={}, naval_unit_details={}, support_unit_details={}):
        """Creates and populates a nation form"""
        # First create the form class with all fields
        form_class = cls.create_form_class(schema, job_details, land_unit_details, naval_unit_details, support_unit_details)
        
        # Create form instance
        if formdata:
            form = form_class(formdata=formdata)
        elif nation:
            form = form_class()
            form.load_form_from_item(nation, schema)
        else:
            form = form_class()
            # No nation yet (the "new nation" form) — the shared/generic
            # load_form_from_item above is never reached in this branch, but
            # technologies still needs its per-tech costs initialized (see
            # OverallTechDict.load_form_from_item's docstring) rather than
            # left at each field's raw WTForms default of 0.
            form.technologies.form.load_form_from_item(None, schema)

        return form
    
    def populate_linked_fields(self, schema, dropdown_options, item=None):
        """Populates all linked fields with their options"""
        from time import perf_counter as _pc
        from flask import current_app as _app
        _t0 = _pc()

        for field_name, field_schema in schema.get("properties", {}).items():
            if field_schema.get("bsonType") == "linked_object":
                self.populate_select_field(field_name, self[field_name], schema, dropdown_options)
            elif field_schema.get("bsonType") == "enum":
                choices = [(v, v) for v in field_schema.get("enum", [])]
                field = getattr(self, field_name)
                field.choices = choices
        _t1 = _pc()

        if hasattr(self, 'progress_quests'):
            nation_data = {}
            for field_name, field in self._fields.items():
                if hasattr(field, 'data') and field.data is not None:
                    nation_data[field_name] = field.data
            available_slots = self.get_available_slots(nation_data, schema)
            for quest_field in self.progress_quests:
                if hasattr(quest_field, 'slot'):
                    quest_field.slot.choices = available_slots
            if hasattr(self, 'shared_quests'):
                from app_core import mongo as _mongo
                disease_choices = [("", "None")] + [
                    (str(d["_id"]), d.get("name", str(d["_id"])))
                    for d in _mongo.db.diseases.find({}, {"name": 1}).sort("name", 1)
                ]
                for sq_field in self.shared_quests:
                    sq_field.disease.choices = disease_choices
                    if hasattr(sq_field, 'slot'):
                        sq_field.slot.choices = available_slots

        if hasattr(self, 'disease_immunities'):
            # disease_immunities stores disease NAMES, not ids (see
            # helpers.disease_helpers.nation_is_immune_to_disease) — a plain
            # name is what admins can type/see directly on the disease item
            # page, and matches the field's existing name-based lookup.
            from app_core import mongo as _mongo
            immunity_choices = [("", "-- Select Disease --")] + [
                (d["name"], d["name"])
                for d in _mongo.db.diseases.find({}, {"name": 1}).sort("name", 1)
                if d.get("name")
            ]
            for entry in self.disease_immunities:
                entry.choices = immunity_choices
        _t2 = _pc()

        district_choices = [("", "Empty Slot")]
        for district_field in self.districts:
            district_field.form.populate_linked_fields(type_options=district_choices)
        _t3 = _pc()

        imperial_district_choices = [("", "Empty Slot")]
        imperial_districts = json_data.get("nation_imperial_districts", {})
        for district_key, district_data in imperial_districts.items():
            imperial_district_choices.append((district_key, district_data["display_name"]))
        self.imperial_district.form.populate_linked_fields(type_options=imperial_district_choices)
        _t4 = _pc()

        nation_researched = set()
        if item:
            nation_researched = {k for k, v in item.get("technologies", {}).items() if v.get("researched")}
        city_choices = [("", "Empty Slot")]
        cities = json_data.get("cities", {})
        for city_key, city_data in cities.items():
            req_tech = city_data.get("requirements", {}).get("tech")
            if req_tech and req_tech not in nation_researched:
                continue
            city_choices.append((city_key, city_data["display_name"]))
        wall_choices = [("", "No Walls")]
        walls = json_data.get("walls", {})
        for wall_key, wall_data in walls.items():
            wall_choices.append((wall_key, wall_data["display_name"]))
        for city_field in self.cities:
            city_field.form.populate_linked_fields(type_options=city_choices, wall_options=wall_choices)
        _t5 = _pc()

        def _ms(a, b): return f"{(b-a)*1000:.0f}ms"
        _app.logger.warning(
            "[POPULATE_LINKED] schema_loop=%s progress_quests=%s districts=%s "
            "imperial_district=%s cities=%s | TOTAL=%s",
            _ms(_t0, _t1), _ms(_t1, _t2), _ms(_t2, _t3),
            _ms(_t3, _t4), _ms(_t4, _t5), _ms(_t0, _t5),
        )

class JobForm(BaseSchemaForm):
    """Form to change jobs without needing to request a full nation edit"""
    # Add dynamic law fields from schema
    @classmethod
    def create_form_class(cls, schema, job_details):
        """Creates a form class with additional fields from schema"""
        JobAssignmentDict.create_form_class(job_details)
        cls.jobs = FormField(JobAssignmentDict)

        return cls
    
    @classmethod
    def create_form(cls, schema, nation=None, formdata=None, job_details={}):
        """Creates and populates a nation form"""
        # First create the form class with all fields
        form_class = cls.create_form_class(schema, job_details)
        
        # Create form instance
        if formdata:
            form = form_class(formdata=formdata)
        elif nation:
            form = form_class()
            form.load_form_from_item(nation.get("jobs", {}), schema)
        else:
            form = form_class()
        
        return form

    def load_form_from_item(self, item, schema):
        """Loads form data from a database item"""

        if not item:
            return

        for job_key, job_val in item.items():
                job_field = getattr(self.jobs, job_key, None)
                if job_field:
                    job_field.data = job_val
    
    def populate_linked_fields(self, schema, dropdown_options, item=None):
        """Populates all linked fields with their options.

        `item` is accepted-but-unused here purely so call sites that pass it
        (routes/data_item_routes.py) can treat every BaseSchemaForm subclass
        uniformly — JobForm has no progress_quests field to populate.
        """
        for field_name, field_schema in schema.get("properties", {}).items():
            if field_schema.get("collections"):
                self.populate_select_field(field_name, self[field_name], schema, dropdown_options)

class DiseaseForm(BaseSchemaForm):
    """Bespoke form for disease definitions — the generic DynamicSchemaForm
    cannot render/round-trip the nested stage/effect object arrays."""

    name = StringField("Name", validators=[DataRequired(), wtforms_validate_name])
    description = TextAreaField("Description")
    rating = SelectField("Rating", choices=[])
    job_type = StringField("Job Type", validators=[DataRequired()])
    job_production = FieldList(FormField(KeyValueEffectForm), min_entries=0)
    job_upkeep = FieldList(FormField(KeyValueEffectForm), min_entries=0)
    natural_cure_chance = FloatField("Natural Cure Chance", validators=[Optional()], default=0)
    job_death_chance = FloatField("Job Death Chance", validators=[Optional()], default=0)
    infectivity = SelectField("Infectivity", choices=[])
    difficulty = SelectField("Cure Difficulty", choices=[])
    cure_progress = IntegerField("Cure Progress", validators=[Optional()], default=0)
    cured = BooleanField("Cure Discovered")
    changes_race = BooleanField("Changes Race")
    race_prefix = StringField("Derived Race Prefix")
    race_positive_trait = StringField("Derived Race Positive Trait")
    race_negative_trait = StringField("Derived Race Negative Trait")
    accepted_spread_jobs = FieldList(StringField("Job Key"), min_entries=0)
    accepted_spread_chance = FloatField("Accepted Spread Chance", validators=[Optional()], default=0)
    stages = FieldList(FormField(DiseaseStageForm), min_entries=0)

    @classmethod
    def create_form(cls, schema, item=None, formdata=None):
        if formdata:
            form = cls(formdata=formdata, schema=schema)
        elif item:
            form = cls(schema=schema)
            form.load_form_from_item(item, schema)
        else:
            form = cls(schema=schema)

        props = schema.get("properties", {})
        for enum_field in ("rating", "infectivity", "difficulty"):
            getattr(form, enum_field).choices = [
                (v, v) for v in props.get(enum_field, {}).get("enum", [])
            ]
        return form

    def load_form_from_item(self, item, schema):
        # The generic loader maps _id → item_id only on top-level array entries;
        # pre-map ids on the stages' inner effect lists so they round-trip.
        item = deepcopy(item)
        for stage in item.get("stages", []) or []:
            if not isinstance(stage, dict):
                continue
            for lst_key in ("job_production_override", "job_upkeep_override", "nation_modifiers"):
                for entry in stage.get(lst_key, []) or []:
                    if isinstance(entry, dict) and "_id" in entry:
                        entry["item_id"] = str(entry["_id"])
        super().load_form_from_item(item, schema)


class NewCharacterForm(BaseSchemaForm):
    """Form for creating a new character"""
    name = StringField("Name", validators=[DataRequired(), wtforms_validate_name])
    
    player = SelectField("Player", choices=[])
    creator = SelectField("Creator", choices=[])

    character_type = SelectField("Character Type", choices=[])
    character_subtype = SelectField("Character Subtype", choices=[])

    race = SelectField("Race", choices=[])
    culture = SelectField("Culture", choices=[])
    religion = SelectField("Religion", choices=[])
    
    ruling_nation_org = SelectField("Ruling Nation/Organization", choices=[])
    region = SelectField("Region", choices=[])

    strengths = SelectMultipleField("Strengths", 
        choices=[
            ('rulership', 'Rulership'),
            ('cunning', 'Cunning'),
            ('charisma', 'Charisma'),
            ('prowess', 'Prowess'),
            ('magic', 'Magic'),
            ('strategy', 'Strategy')
        ],
        option_widget=widgets.CheckboxInput(),
        widget=widgets.ListWidget(prefix_label=False)
    )

    weaknesses = SelectMultipleField("Weaknesses", 
        choices=[
            ('rulership', 'Rulership'),
            ('cunning', 'Cunning'),
            ('charisma', 'Charisma'),
            ('prowess', 'Prowess'),
            ('magic', 'Magic'),
            ('strategy', 'Strategy')
        ],
        option_widget=widgets.CheckboxInput(),
        widget=widgets.ListWidget(prefix_label=False)
    )

    random_stats = IntegerField("Random Stats", validators=[NumberRange(min=0)], default=0)

    positive_titles = FieldList(SelectField("Positive Titles", choices=[]), min_entries=3)

    negative_titles = FieldList(SelectField("Negative Titles", choices=[]), min_entries=0)

    positive_quirk = SelectField("Positive Quirk", choices=[])
    negative_quirk = SelectField("Negative Quirk", choices=[])

    modifiers = FieldList(FormField(ModifierForm), min_entries=0)

    submit = SubmitField("Create Character")

    @classmethod
    def create_form_class(cls, schema):
        """Creates a form class with additional fields from schema"""
        for field_name, field_schema in schema.get("properties", {}).items():
            if field_schema.get("bsonType") == "enum" and not field_schema.get("calculated", False):
                choices = [(v, v) for v in field_schema.get("enum", [])]
                field = SelectField(
                    field_schema.get("label", field_name),
                    choices=choices,
                    default=field_schema.get("default")
                )
                setattr(cls, field_name, field)

        return cls


    @classmethod
    def create_form(cls, schema, item=None, formdata=None):
        """Creates and populates a nation form"""
        # First create the form class with all fields
        form_class = cls.create_form_class(schema)
        
        # Create form instance
        if formdata:
            form = form_class(formdata=formdata)
        elif item:
            form = form_class()
            form.load_form_from_item(item, schema)
        else:
            form = form_class()

        return form

class ConcessionDict(Form):
    """Form for handling nation concessions as a dictionary"""
    resource = StringField("Resource")
    amount = IntegerField("Amount", default=0)
    
    class Meta:
        csrf = False

# Global form generator instance
form_generator = FormGenerator()



def wtform_to_json(form):
    """Convert a WTForm to a JSON-serializable dictionary
    
    Args:
        form: A WTForm instance
        
    Returns:
        dict: A JSON-serializable dictionary with field data and metadata
    """
    result = {}
    
    for field_name, field in form._fields.items():
        # Skip CSRF token and other special fields
        if field_name in ('csrf_token', 'submit'):
            continue
            
        # Handle nested FormField
        if hasattr(field, 'form'):
            if isinstance(field, FormField):
                result[field_name] = wtform_to_json(field.form)
            elif isinstance(field, FieldList) and len(field.entries) > 0:
                result[field_name] = [wtform_to_json(entry) for entry in field.entries]
        else:
            # Regular field
            field_data = {
                'data': field.data,
                'id': field.id,
                'name': field.name,
                'type': field.type
            }
            
            # Add choices for select fields
            if hasattr(field, 'choices') and field.choices:
                field_data['choices'] = [{'value': value, 'label': label} 
                                        for value, label in field.choices]
                
            result[field_name] = field_data
    
    return result
