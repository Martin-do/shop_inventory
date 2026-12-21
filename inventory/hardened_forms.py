from .forms import ProductForm


class AuditedProductForm(ProductForm):
    """Catalogue-only product form.

    Stock quantities are no longer edited directly on the product form; all
    stock changes go through Supplier Receipts or Stocktake.
    """
