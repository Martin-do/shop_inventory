from django.contrib import admin

from .models import Category, DailyClose, Product, Sale, SaleItem, StaffNotification, StockMovement, UserProfile


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ["user", "role"]
    list_filter = ["role"]
    search_fields = ["user__username", "user__first_name", "user__last_name"]


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    search_fields = ["name"]


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ["name", "barcode", "selling_price", "stock_on_hand", "reorder_level", "is_active"]
    list_filter = ["is_active", "category"]
    search_fields = ["name", "barcode"]


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = ["product", "movement_type", "quantity", "created_at", "note"]
    list_filter = ["movement_type", "created_at"]
    search_fields = ["product__name", "product__barcode", "note"]


class SaleItemInline(admin.TabularInline):
    model = SaleItem
    extra = 0


@admin.register(Sale)
class SaleAdmin(admin.ModelAdmin):
    list_display = ["id", "created_at", "cashier_name", "total", "amount_paid", "change_due"]
    inlines = [SaleItemInline]


@admin.register(DailyClose)
class DailyCloseAdmin(admin.ModelAdmin):
    list_display = ["business_date", "trigger_mode", "net_sales_total", "completed_sales_count", "closed_by_name", "closed_at"]
    list_filter = ["trigger_mode", "business_date"]
    search_fields = ["closed_by_name", "notes"]


@admin.register(StaffNotification)
class StaffNotificationAdmin(admin.ModelAdmin):
    list_display = ["title", "recipient", "category", "is_read", "created_at"]
    list_filter = ["category", "is_read", "created_at"]
    search_fields = ["title", "recipient__username"]
