from rest_framework import serializers
from django.core.exceptions import ObjectDoesNotExist
from django.utils.timezone import now
from django.conf import settings
from .models import Customer, CategoryZone, RefinancingInstallment, CategoryZone, CategoryZoneBlock, DebtRefinancing, ServiceCharge, WaterMeter, Manzana, ServiceCut, MeterAssignment, CutBatch, InvoiceInstallment, CashBox, Company, Config, CashOutflow, RefinancingInstallment, InvoiceConcept, CashMovement, DebtDetail, CashConcept, Reading, ReadingGeneration, Invoice, Category, Via, Calle, InvoiceDebt, Zona, Debt, InvoicePayment, DailyCashReport
from .utils import next_month_date, get_reading_status
from django.db import transaction
from django.db.models import Sum

from rest_framework.exceptions import ValidationError
from django.contrib.auth import get_user_model

from decimal import Decimal, ROUND_HALF_UP
import os
import logging
import traceback

logger = logging.getLogger(__name__)

User = get_user_model()

class ZonaSerializer(serializers.ModelSerializer):

    class Meta:

        model = Zona
        fields = '__all__'

class ManzanaSerializer(serializers.ModelSerializer):

    zona = ZonaSerializer(read_only=True)

    class Meta:

        model = Manzana
        fields = '__all__'

class CategoryZoneSerializer(serializers.ModelSerializer):

    class Meta:

        model = CategoryZone
        fields = '__all__'

class ManzanaSimpleSerializer(serializers.ModelSerializer):

    selected = serializers.SerializerMethodField()

    class Meta:
        model = Manzana
        fields = (
            "id",
            "codigo",
            "selected",
        )

    def get_selected(self, obj):

        category_zone = self.context.get("category_zone")

        if not category_zone:
            return False

        return category_zone.included_blocks.filter(
            block=obj
        ).exists()

class ZonaWithBlocksSerializer(serializers.ModelSerializer):

    category = serializers.SerializerMethodField()
    selected = serializers.SerializerMethodField()
    manzanas = serializers.SerializerMethodField()
    apply_all = serializers.SerializerMethodField()

    class Meta:
        model = Zona
        fields = (
            "id",
            "codigo",
            "name",
            "category",
            "selected",
            "apply_all",
            "manzanas",
        )

    def get_category_zone(self, obj):
        return obj.categories.first()

    def get_category(self, obj):

        category_zone = self.get_category_zone(obj)

        if not category_zone:
            return None

        return category_zone.category_id

    def get_selected(self, obj):

        return self.get_category_zone(obj) is not None

    def get_manzanas(self, obj):

        category_zone = self.get_category_zone(obj)

        return ManzanaSimpleSerializer(
            obj.manzanas.all(),
            many=True,
            context={
                "category_zone": category_zone
            }
        ).data

    def get_apply_all(self, obj):

        category_zone = self.get_category_zone(obj)

        if not category_zone:
            return True  # o False, según el comportamiento por defecto que quieras

        return category_zone.apply_all
    
class CalleSerializer(serializers.ModelSerializer):

    via_name = serializers.CharField(source='via.name', read_only=True)

    class Meta:

        model = Calle
        fields = ['id', 'via', 'via_name', 'name','codigo','zona']

class CategorySerializer(serializers.ModelSerializer):

    class Meta:
        
        model = Category
        fields = '__all__'

class DebtDetailSerializer(serializers.ModelSerializer):

    class Meta:
        model = DebtDetail
        fields = "__all__"

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Agregar toda la data del cliente usando CustomerSerializer
        data['concept'] = CashConceptSerializer(instance.concept).data
        return data

class DebtSerializer(serializers.ModelSerializer):

    details = DebtDetailSerializer(many=True, read_only=True)

    class Meta:
        model = Debt
        fields = '__all__'

class CustomerSerializer(serializers.ModelSerializer):

    total_debt = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    current_meter = serializers.SerializerMethodField()

    class Meta:

        model = Customer
        fields = '__all__'

    def to_representation(self, instance):

        data = super().to_representation(instance)

        data['category'] = CategorySerializer(instance.category).data

        # calle como objeto
        if instance.calle:
            data['calle'] = CalleSerializer(instance.calle).data
        else:
            data['calle'] = None

        # calle como objeto
        if instance.zona:
            data['zona'] = ZonaSerializer(instance.zona).data
        else:
            data['zona'] = None

        if instance.manzana:
            data['manzana'] = ManzanaSerializer(instance.manzana).data
        else:
            data['manzana'] = None

        return data
    
    def get_current_meter(self, obj):

        assignment = obj.meterassignment_set.filter(
            is_active=True
        ).select_related('meter').first()

        if not assignment:
            return None

        return {
            "id": assignment.meter.id,
            "code": assignment.meter.code,
            "status": assignment.meter.status
        }

class CustomerWithDebtsSerializer(serializers.ModelSerializer):

    calle = CalleSerializer()
    zona = ZonaSerializer()
    debts = serializers.SerializerMethodField()
    total_debt = serializers.SerializerMethodField()

    class Meta:
        model = Customer
        fields = '__all__'

    def get_debts(self, obj):
        # solo traemos las deudas pendientes
        debts = obj.debts.filter(paid=False).order_by("-period")
        return DebtSerializer(debts, many=True).data
    
    def get_total_debt(self, obj):
        # Sumamos las deudas pendientes
        return obj.debts.filter(paid=False).aggregate(total=Sum("amount"))["total"] or 0

class CustomerWaterMeterSerializer(serializers.ModelSerializer):

    zona = ZonaSerializer()
    manzana = ManzanaSerializer()
    category = CategorySerializer()

    class Meta:

        model = Customer
        fields = '__all__'

class WaterMeterSerializer(serializers.ModelSerializer):

    current_customer = serializers.SerializerMethodField()

    class Meta:
        model = WaterMeter
        fields = '__all__'  # incluye el campo extra automáticamente

    def get_current_customer(self, obj):

        assignment = obj.assignments.filter(is_active=True)\
            .select_related('customer')\
            .first()

        if not assignment:
            return None

        return {
            "id": assignment.customer.id,
            "full_name": assignment.customer.full_name,
            "number": assignment.customer.number
        }

class MeterAssignmentSerializer(serializers.ModelSerializer):

    customer = CustomerWaterMeterSerializer()
    meter = WaterMeterSerializer()
    current_observation = serializers.CharField(read_only=True)

    can_edit_previous = serializers.SerializerMethodField()

    previous_reading = serializers.DecimalField(
        max_digits=10,
        decimal_places=3,
        read_only=True
    )

    previous_consumption = serializers.DecimalField(
        max_digits=10,
        decimal_places=3,
        read_only=True
    )

    previous_period = serializers.DateField(
        read_only=True
    )

    has_current_reading = serializers.IntegerField(
        read_only=True
    )

    current_reading_value = serializers.DecimalField(
        max_digits=10,
        decimal_places=3,
        read_only=True
    )

    current_consumption = serializers.DecimalField(
        max_digits=10,
        decimal_places=3,
        read_only=True
    )

    class Meta:
        model = MeterAssignment

        fields = [
            'id',

            'customer',
            'meter',

            'installation_date',
            'removal_date',
            'is_active',

            # annotations
            'previous_reading',
            'previous_consumption',
            'previous_period',
            'has_current_reading',
            'current_reading_value',
            'current_consumption',
            'current_observation',
            'can_edit_previous',
        ]


    def get_can_edit_previous(self, obj):

        previous = obj.previous_reading

        if previous is None:
           return True

        return float(previous) <= 0

class CashBoxSerializer(serializers.ModelSerializer):

    user = serializers.SerializerMethodField(read_only=True)

    class Meta:

        model = CashBox
        fields = '__all__'

    def get_user(self, obj):
        try:
            user = User.objects.get(id=obj.user_id)
            return {
                "id": user.id,
                "username": user.username,
                "email": user.email,
            }
        except User.DoesNotExist:
            return None

class DailyCashReportSerializer(serializers.ModelSerializer):

    class Meta:

        model = DailyCashReport
        fields = '__all__'

class CashConceptSerializer(serializers.ModelSerializer):

    system_key_name = serializers.CharField(
        source='get_system_key_display',
        read_only=True
    )

    class Meta:
        model = CashConcept
        fields = "__all__"

class MorosidadSerializer(serializers.ModelSerializer):
    
    last_reading_status = serializers.SerializerMethodField()
    last_due_date = serializers.SerializerMethodField()
    total_debt = serializers.SerializerMethodField()
    unpaid_months = serializers.SerializerMethodField()
    has_pending_cut = serializers.BooleanField(read_only=True)
    has_executed_cut = serializers.BooleanField(read_only=True)

    class Meta:
        model = Customer
        fields = [
            "id",
            "full_name",
            "codigo",
            "address",
            "number",
            "last_reading_status",
            "last_due_date",
            "total_debt",
            "unpaid_months",
            "has_pending_cut",
            "has_executed_cut"
        ]

    def get_last_reading_status(self, obj):
    
        d = obj.debts.filter(paid=False).order_by('-period').first()
        return "overdue" if d else None

    def get_last_due_date(self, obj):
        d = obj.debts.filter(paid=False).order_by('-period').first()
        return d.reading.date_of_due if (d and d.reading) else None

    def get_total_debt(self, obj):

        return obj.total_debt or 0

    def get_unpaid_months(self, obj):
        
        return obj.unpaid_months if hasattr(obj, 'unpaid_months') else 0

class ReadingSerializer(serializers.ModelSerializer):

    class Meta:
        model = Reading
        fields = '__all__'
    
    def validate(self, data):
        
        customer = data.get('customer', self.instance.customer if self.instance else None)
        period = data.get('period', self.instance.period if self.instance else None)
        current_reading = data.get('current_reading', self.instance.current_reading if self.instance else None)

        if not customer or not period:

            return data

        # ✅ Solo aplicar validaciones si el cliente tiene medidor
        if not customer.has_meter:
            
            return data

        # 1) Evitar lecturas duplicadas en el mismo mes y cliente
        qs = Reading.objects.filter(
            customer=customer,
            period__year=period.year,
            period__month=period.month
        )

        if self.instance:

            qs = qs.exclude(id=self.instance.id)

        if qs.exists():

            raise ValidationError(
                "Ya existe una lectura registrada para este cliente en el mismo mes."
            )

        meter = data.get(
            'meter',
            self.instance.meter if self.instance else None
        )

        # Buscar lectura anterior y siguiente
        prev_reading = Reading.objects.filter(
            customer=customer, period__lt=period
        ).order_by("-period").first()


        next_reading = Reading.objects.filter(
            customer=customer, period__gt=period
        ).order_by("period").first()

        # --- VALIDACIÓN LECTURA MENOR ---
        if prev_reading:

            # Solo validar continuidad si es el mismo medidor
            if meter and prev_reading.meter_id == meter.id:

                if current_reading < prev_reading.current_reading:
                    raise ValidationError(
                        f"La lectura no puede ser menor que la de "
                        f"{prev_reading.period} "
                        f"({prev_reading.current_reading})."
                    )

            else:

                # Cambió de medidor.
                # La lectura inicia desde previous_reading enviado.
                manual_previous = data.get(
                    'previous_reading',
                    Decimal('0.000')
                )

                if current_reading < manual_previous:
                    raise ValidationError(
                        "La lectura actual no puede ser menor que "
                        "la lectura anterior del nuevo medidor."
                    )

        else:

            manual_previous = data.get(
                'previous_reading',
                Decimal('0.000')
            )

            if current_reading < manual_previous:
                raise ValidationError(
                    "La lectura actual no puede ser menor que "
                    "la lectura anterior ingresada."
                )
            
        # --- VALIDACIÓN LECTURA MAYOR ---
        if next_reading:

            if current_reading > next_reading.current_reading:

                raise ValidationError(f"La lectura no puede ser mayor que la de {next_reading.period} ({next_reading.current_reading}).")
            
        # 2) Evitar registrar un mes anterior si ya existe uno posterior
        future_qs = Reading.objects.filter(
            customer=customer,
            period__gt=period
        )
        if future_qs.exists():
            raise ValidationError(
                "No se puede registrar o editar porque existen lecturas posteriores."
            )

        # 3) Verificar que no se salten meses.
        #    Obtenemos la última lectura (mes anterior) y comprobamos que la nueva sea el mes siguiente.
        last_reading = Reading.objects.filter(
            customer=customer,
            period__lt=period
        ).order_by('-period').first()

        if last_reading:

            expected_next_date = next_month_date(last_reading.period)

            if (
                period.year != expected_next_date.year
                or period.month != expected_next_date.month
            ):
                raise ValidationError(
                    "Debes registrar el mes consecutivo. "
                    "El siguiente mes esperado es: "
                    f"{expected_next_date.strftime('%B %Y')}"
                )

            # Solo validar continuidad de lectura
            # si sigue siendo el mismo medidor
            if meter and last_reading.meter_id == meter.id:

                if current_reading < last_reading.current_reading:
                    raise ValidationError(
                        "La lectura actual no puede ser menor "
                        "que la última lectura registrada."
                    )

        return data

class ReadingGenerationSerializer(serializers.ModelSerializer):

    created_by_name = serializers.SerializerMethodField()

    class Meta:

        model = ReadingGeneration
        fields = '__all__'

    def get_created_by_name(self, obj):
        
        return obj.created_by.get_username() if obj.created_by else "Sistema"

class InvoiceDebtSerializer(serializers.ModelSerializer):

    class Meta:

        model = InvoiceDebt
        fields = ['debt']

class InvoiceConceptSerializer(serializers.ModelSerializer):

    concept = serializers.PrimaryKeyRelatedField(queryset=CashConcept.objects.all())

    service_charge_id = serializers.IntegerField(
        required=False,
        allow_null=True
    )

    class Meta:
        model = InvoiceConcept
        exclude = ['invoice']  # 👈 no se envía desde Angular
        
class InvoicePaymentSerializer(serializers.ModelSerializer):

    class Meta:
        model = InvoicePayment
        exclude = ['invoice']
        read_only_fields = ['created_at']

class InvoiceInstallmentSerializer(serializers.ModelSerializer):

    class Meta:
        model = InvoiceInstallment
        fields = ['installment', 'total']
        extra_kwargs = {
            'total': {'required': False} 
        }

class InvoiceSerializer(serializers.ModelSerializer):

    customer = serializers.PrimaryKeyRelatedField(
        queryset=Customer.objects.all(),
        required=False,
        allow_null=True
    )

    invoice_concepts = InvoiceConceptSerializer(
        many=True,
        required=False
    )

    invoice_debts = InvoiceDebtSerializer(
        many=True,
        required=False
    )

    invoice_payments = InvoicePaymentSerializer(
        many=True,
        required=False
    )

    invoice_installments = InvoiceInstallmentSerializer(
        many=True,
        required=False
    )

    class Meta:
        model = Invoice
        fields = "__all__"
        read_only_fields = ["user_id"]

    def to_representation(self, instance):
        data = super().to_representation(instance)

        if instance.customer:
            data["customer"] = CustomerSerializer(instance.customer).data

        data["reference_display"] = instance.get_reference_display()

        return data

    def create(self, validated_data):
        request = self.context.get("request")

        if request is None:
            raise serializers.ValidationError({
                "error": "No se encontró la solicitud para registrar el usuario."
            })

        debts_data = validated_data.pop("invoice_debts", [])
        concepts_data = validated_data.pop("invoice_concepts", [])
        payments_data = validated_data.pop("invoice_payments", [])
        installments_data = validated_data.pop("invoice_installments", [])

        if not debts_data and not concepts_data and not installments_data:
            raise serializers.ValidationError({
                "error": "Debe incluir deudas, cuotas o conceptos para registrar la factura."
            })

        categories = []

        if debts_data:
            categories.append("debt")

        if concepts_data:
            categories.append("concept")

        if installments_data:
            categories.append("fractionate")

        if not categories:
            raise serializers.ValidationError({
                "error": "Debe incluir deudas, cuotas o conceptos para registrar la factura."
            })

        validated_data["reference"] = (
            categories[0] if len(categories) == 1 else "mixed"
        )

        if not payments_data:
            raise serializers.ValidationError({
                "invoice_payments": "Debe incluir al menos un pago."
            })

        validated_data["user_id"] = request.user.pk

        # Si no se envió cliente, se usa el cliente genérico.
        if not validated_data.get("customer"):
            try:
                validated_data["customer"] = Customer.objects.get(
                    codigo="00000"
                )
            except Customer.DoesNotExist:
                raise serializers.ValidationError({
                    "error": "No existe el cliente genérico con código '00000'."
                })

        try:
            with transaction.atomic():
                invoice = Invoice.objects.create(**validated_data)
                total = Decimal("0.00")

                # Registrar todas las deudas seleccionadas.
                selected_debts = [
                    item["debt"] for item in debts_data
                ]
                selected_debts.sort(key=lambda debt: debt.period)

                for item in debts_data:
                    debt = item["debt"]

                    if debt.paid:
                        raise serializers.ValidationError({
                            "error": f"La deuda {debt.id} ya está pagada."
                        })

                    InvoiceDebt.objects.create(
                        invoice=invoice,
                        debt=debt,
                        total=debt.amount
                    )

                    debt.paid = True
                    debt.save()

                    if debt.reading:
                        debt.reading.paid = True
                        debt.reading.save(skip_process=True)

                    total += Decimal(str(debt.amount))

                # Registrar todos los conceptos seleccionados.
                for item in concepts_data:
                    concept = item["concept"]
                    total_concept = Decimal(
                        str(item.get("total", "0.00"))
                    )
                    description = item.get("description")
                    service_charge_id = item.get("service_charge_id")

                    InvoiceConcept.objects.create(
                        invoice=invoice,
                        concept=concept,
                        description=description,
                        total=total_concept
                    )

                    if service_charge_id:
                        service_charge = ServiceCharge.objects.filter(
                            id=service_charge_id,
                            status="pending"
                        ).first()

                        if service_charge:
                            service_charge.status = "paid"
                            service_charge.invoice = invoice
                            service_charge.save()

                    total += total_concept

                # Registrar todas las cuotas seleccionadas.
                for item in installments_data:
                    cuota = item["installment"]

                    if cuota.paid:
                        raise serializers.ValidationError({
                            "error": f"La cuota {cuota.id} ya está pagada."
                        })

                    InvoiceInstallment.objects.create(
                        invoice=invoice,
                        installment=cuota,
                        total=cuota.total_amount
                    )

                    cuota.paid = True
                    cuota.save()

                    refinancing = cuota.refinancing

                    if not refinancing.installment_details.filter(
                        paid=False
                    ).exists():
                        refinancing.paid = True
                        refinancing.save()

                    total += Decimal(str(cuota.total_amount))

                # Registrar los pagos y comprobar que cubran el total.
                payments_total = Decimal("0.00")
                created_payments = []

                for item in payments_data:
                    payment_total = Decimal(str(item["total"]))

                    payment = InvoicePayment.objects.create(
                        invoice=invoice,
                        method=item["method"],
                        total=payment_total,
                        reference=item.get("reference"),
                        cashbox=item["cashbox"]
                    )

                    created_payments.append((payment, item))
                    payments_total += payment_total

                payments_total = payments_total.quantize(
                    Decimal("0.01"),
                    rounding=ROUND_HALF_UP
                )
                total = total.quantize(
                    Decimal("0.01"),
                    rounding=ROUND_HALF_UP
                )

                if payments_total != total:
                    raise serializers.ValidationError({
                        "payments": (
                            f"Los pagos ({payments_total}) no cuadran "
                            f"con el total ({total})."
                        )
                    })

                # Se conserva el comportamiento de tu código: los movimientos
                # de caja se asocian al primer pago registrado.
                payment, payment_data = created_payments[0]

                # Movimientos por detalles de cada deuda.
                for invoice_debt in invoice.invoice_debts.all():
                    for detail in invoice_debt.debt.details.all():
                        CashMovement.objects.create(
                            cashbox=payment_data["cashbox"],
                            concept=detail.concept,
                            method=payment_data["method"],
                            total=detail.amount,
                            reference=payment_data.get("reference"),
                            invoice_payment=payment
                        )

                # Movimientos por cada concepto pagado.
                for invoice_concept in invoice.invoice_concepts.all():
                    CashMovement.objects.create(
                        cashbox=payment_data["cashbox"],
                        concept=invoice_concept.concept,
                        method=payment_data["method"],
                        total=invoice_concept.total,
                        reference=payment_data.get("reference"),
                        invoice_payment=payment
                    )

                # Movimientos por cuotas.
                if invoice.invoice_installments.exists():
                    installment_concept = CashConcept.objects.filter(
                        system_key="price_installment"
                    ).first()

                    if not installment_concept:
                        raise serializers.ValidationError({
                            "error": (
                                "No existe el concepto de caja "
                                "'price_installment'."
                            )
                        })

                    for invoice_installment in (
                        invoice.invoice_installments.all()
                    ):
                        CashMovement.objects.create(
                            cashbox=payment_data["cashbox"],
                            concept=installment_concept,
                            method=payment_data["method"],
                            total=invoice_installment.total,
                            reference=payment_data.get("reference"),
                            invoice_payment=payment
                        )

                invoice.total = total
                invoice.save()

                return invoice

        except serializers.ValidationError:
            raise

        except Exception as error:
            logger.exception("Error registrando factura")

            traceback_info = traceback.extract_tb(error.__traceback__)
            last_frame = traceback_info[-1] if traceback_info else None

            raise serializers.ValidationError({
                "error": str(error),
                "type": error.__class__.__name__,
                "file": last_frame.filename if last_frame else None,
                "line": last_frame.lineno if last_frame else None,
                "function": last_frame.name if last_frame else None,
            })
        
class InvoiceAutoSerializer(serializers.Serializer):
    
    customer_id = serializers.IntegerField()
    debt_ids = serializers.ListField(
        child=serializers.IntegerField(),
        allow_empty=False
    )
    payment_reference = serializers.CharField()
    method = serializers.CharField()

    def validate(self, data):
        """
        Validaciones mínimas y técnicas.
        No reglas humanas (eso ya lo decidió MP).
        """

        customer_id = data["customer_id"]
        debt_ids = data["debt_ids"]

        customer = Customer.objects.filter(id=customer_id).first()
        if not customer:
            raise serializers.ValidationError("Cliente no existe.")

        debts = Debt.objects.filter(
            id__in=debt_ids,
            customer=customer,
            paid=False
        ).order_by("period")

        if not debts.exists():
            raise serializers.ValidationError("No hay deudas válidas para pagar.")
        
        data["customer"] = customer
        data["debts"] = debts

        return data
    
    def create(self, validated_data):
        
        customer = validated_data["customer"]
        debts = validated_data["debts"]
        payment_reference = validated_data["payment_reference"]
        method = validated_data["method"]

        with transaction.atomic():

            cashbox = CashBox.objects.first() 

            #  Crear factura
            invoice = Invoice.objects.create(
                customer=customer,
                reference="debt",
                notes="Pago online Mercado Pago",
                payment_reference=payment_reference,
                payment_origin="gateway",
            )

            total = 0

            # Relacionar deudas
            for debt in debts:
                InvoiceDebt.objects.create(
                    invoice=invoice,
                    debt=debt,
                    total=debt.amount
                )

                debt.paid = True
                debt.save()

                if debt.reading:
                    debt.reading.paid = True
                    debt.reading.save(skip_process=True)

                total += debt.amount

            # Registrar pago (ONLINE → sin caja)
            payment = InvoicePayment.objects.create(
                invoice=invoice,
                method=method,
                total=total,
                reference=payment_reference,
                cashbox=cashbox
            )

            # 4️⃣ Movimientos contables
            for debt in debts:
                for detail in debt.details.all():
                    CashMovement.objects.create(
                        cashbox=cashbox,
                        concept=detail.concept,
                        method=method,
                        total=detail.amount,
                        reference=payment_reference,
                        invoice_payment=payment
                    )

            # 5️⃣ Total factura
            invoice.total = total
            invoice.save()

        return invoice

class ViaSerializer(serializers.ModelSerializer):


    class Meta:
        
        model = Via
        fields = '__all__'

class CompanySerializer(serializers.ModelSerializer):

    class Meta:
        model = Company
        fields = '__all__'

    def update(self, instance, validated_data):
        # Verificar si hay un nuevo logo
        new_logo = validated_data.get("logo", None)
        if new_logo and instance.logo:
            # Eliminar el logo anterior del sistema de archivos
            old_logo_path = os.path.join(settings.MEDIA_ROOT, str(instance.logo))
            if os.path.exists(old_logo_path):
                os.remove(old_logo_path)

        instance.logo = new_logo if new_logo else instance.logo  # Mantener el anterior si no se envía nuevo
        instance.name = validated_data.get("name", instance.name)
        instance.ruc = validated_data.get("ruc", instance.ruc)
        instance.address = validated_data.get("address", instance.address)

        instance.save()
        return instance

class CashOutflowSerializer(serializers.ModelSerializer):

    class Meta:
        model = CashOutflow
        fields = "__all__"

class ConfigSerializer(serializers.ModelSerializer):

    class Meta:
        
        model = Config
        fields = '__all__'

class RefinancingInstallmentSerializer(serializers.ModelSerializer):

    class Meta:
        model = RefinancingInstallment
        fields = [
            'id',
            'number',
            'amount',
            'paid',
            'refinancing'
        ]

class CutBatchSerializer(serializers.ModelSerializer):

    total_cuts = serializers.IntegerField(source="cuts.count", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = CutBatch
        fields = "__all__"

class ServiceCutSerializer(serializers.ModelSerializer):

    result_display = serializers.CharField(source="get_result_display", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:

        model = ServiceCut
        fields = '__all__'

    def to_representation(self, instance):

        data = super().to_representation(instance)

        # Agregar toda la data del cliente usando CustomerSerializer
        data['customer'] = CustomerSerializer(instance.customer).data

        return data

class ServiceChargeSerializer(serializers.ModelSerializer): 

    class Meta:
        
        model = ServiceCharge
        fields = "__all__"

    def to_representation(self, instance):

        data = super().to_representation(instance)
        # Agregar toda la data del cliente usando CustomerSerializer
        data['concept'] = CashConceptSerializer(instance.concept).data
        data['invoice'] = {
            'id': instance.invoice.id,
            'code': instance.invoice.code
        } if instance.invoice else None

        return data

class RefinancingInstallmentSerializer(serializers.ModelSerializer):

    class Meta:

        model = RefinancingInstallment

        fields = [
            'id',
            'number',
            'capital_amount',
            'interest_amount',
            'total_amount',
            'due_date',
            'paid',
            'refinancing'
        ]

class DebtRefinancingSerializer(serializers.ModelSerializer):

    customer_name = serializers.CharField(
        source='customer.full_name',
        read_only=True
    )

    pending_installments = serializers.SerializerMethodField()

    paid_installments = serializers.SerializerMethodField()

    total_paid = serializers.SerializerMethodField()

    total_pending = serializers.SerializerMethodField()

    next_installment = serializers.SerializerMethodField()

    installments_detail = serializers.SerializerMethodField()

    class Meta:

        model = DebtRefinancing

        fields = [

            'id',

            'customer',

            'customer_name',

            # deuda original
            'original_amount',

            # monto refinanciado
            'total_amount',

            # adelanto
            'initial_payment',

            # porcentaje interés
            'interest_rate',

            # interés total
            'interest_amount',

            # total final
            'total_amount_with_interest',

            # cuotas
            'installments',

            'paid',

            'created_at',

            'pending_installments',

            'paid_installments',

            'total_paid',

            'total_pending',

            'next_installment',

            'installments_detail',

            'type'

        ]

    ####################################################
    # CUOTAS PENDIENTES
    ####################################################

    def get_pending_installments(self, obj):

        return obj.installment_details.filter(
            paid=False
        ).count()

    ####################################################
    # CUOTAS PAGADAS
    ####################################################

    def get_paid_installments(self, obj):

        return obj.installment_details.filter(
            paid=True
        ).count()

    ####################################################
    # TOTAL PAGADO
    ####################################################

    def get_total_paid(self, obj):

        total = obj.installment_details.filter(
            paid=True
        ).aggregate(
            total=Sum('total_amount')
        )['total']

        return total or 0

    ####################################################
    # TOTAL PENDIENTE
    ####################################################

    def get_total_pending(self, obj):

        total = obj.installment_details.filter(
            paid=False
        ).aggregate(
            total=Sum('total_amount')
        )['total']

        return total or 0

    ####################################################
    # PRÓXIMA CUOTA
    ####################################################

    def get_next_installment(self, obj):

        installment = (
            obj.installment_details
            .filter(paid=False)
            .order_by('due_date', 'number')
            .first()
        )

        if not installment:
            return None

        return {
            "id": installment.id,
            "number": installment.number,
            "total_amount": installment.total_amount,
            "due_date": installment.due_date,
            "paid": installment.paid
        }

    ####################################################
    # DETALLE CUOTAS
    ####################################################

    def get_installments_detail(self, obj):

        installments = (
            obj.installment_details
            .order_by('number')
        )

        return RefinancingInstallmentSerializer(
            installments,
            many=True
        ).data