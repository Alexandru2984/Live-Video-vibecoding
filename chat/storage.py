from django.contrib.staticfiles.storage import ManifestStaticFilesStorage


class ModuleStaticFilesStorage(ManifestStaticFilesStorage):
    """Also version the imports between JavaScript modules, which are cached for 30 days."""

    support_js_module_import_aggregation = True
