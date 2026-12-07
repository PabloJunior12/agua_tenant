from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from django.template.loader import render_to_string, get_template
from django.http import HttpResponse, FileResponse
from django.conf import settings
from django.utils.timezone import now, localdate
from django.db import transaction, connection, IntegrityError
from django.db.models import Max, Sum, Count, Min, Q, Prefetch, Exists, OuterRef, Subquery, DecimalField, IntegerField, Avg, Value, F, ExpressionWrapper
from django.db.models.functions import Coalesce, Cast
from django.utils.dateparse import parse_date
from django_q.tasks import async_task
from django_tenants.utils import schema_context

from rest_framework.views import APIView
from rest_framework import filters, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.pagination import PageNumberPagination
from rest_framework.exceptions import ValidationError
from rest_framework.generics import ListAPIView

from datetime import datetime, date, timedelta
from weasyprint import HTML
from collections import defaultdict
from babel.dates import format_date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
from dateutil.relativedelta import relativedelta

from apps.agua.core.permissions import GlobalPermissionMixin, TenantPaymentCreatePermission
from apps.tenant.utils.seed import generate_ticket
from apps.tenant.models import Pay, ReceiptBatch
from apps.user.models import User
from apps.user.permissions import IsNotReadOnly

from .models import Customer, CategoryZoneBlock, CategoryZone, ServiceRefinancingDetail, Manzana, CashMovement, ServiceCharge, Manzana, MeterAssignment, ServiceCut, Config, CutBatch, DailyCashReport, DebtRefinancing, DebtRefinancingDetail, RefinancingInstallment, WaterMeter, CashOutflow, CashBox, Reading, DebtDetail, CashConcept, Invoice, Category, Via, Calle, InvoiceDebt, InvoicePayment, Zona, Debt, ReadingGeneration, Company
from .serializers import (
    CustomerSerializer, ServiceCutSerializer, CategoryZoneSerializer, ServiceChargeSerializer, ZonaWithBlocksSerializer, DebtRefinancingSerializer, ManzanaSerializer, MeterAssignmentSerializer, MorosidadSerializer, CutBatchSerializer, WaterMeterSerializer, RefinancingInstallmentSerializer, ViaSerializer, CompanySerializer, CashOutflowSerializer, CalleSerializer, DebtSerializer, CashBoxSerializer, CustomerWithDebtsSerializer,
    ReadingSerializer,  InvoiceSerializer, CategorySerializer, ZonaSerializer, ConfigSerializer, ReadingGenerationSerializer, CashConceptSerializer, DailyCashReportSerializer)

from .filters import ReadingFilter, DebtFilter
from .utils import get_catastral_queryset,  registrar_auditoria, get_concept_total, get_full_catastral_queryset, calcular_igv_simple, obtener_calle, obtener_billing_type, get_morosos_queryset, to_none_if_empty, clean_value, to_none_if_empty_has_meter, to_decimal_or_none, generar_periodos, format_period, generate_daily_report, generar_codigo_medidor_unico, procesar_pago
from .core.mixins import TenantSafeMixin

import re

import io
import pandas as pd
import os
import zipfile
import uuid
import mercadopago

class CustomPagination(PageNumberPagination):

    page_size = 5  # Número de registros por página
    page_size_query_param = 'page_size'  # Permite cambiar el tamaño desde la URL
    max_page_size = 100  # Tamaño máximo permitido

class ServiceChargeViewSet(viewsets.ModelViewSet): 
    
    queryset = ServiceCharge.objects.all().order_by('-status','-id')
    serializer_class = ServiceChargeSerializer
    filter_backends = [DjangoFilterBackend,filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['customer', 'status']  

    def perform_destroy(self, instance):

        if instance.status == 'paid':
            raise ValidationError({"error" :'No se puede eliminar un cargo que ya ha sido pagado.'})

        instance.delete()

class ZonaViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = Zona.objects.all().order_by('id')
    serializer_class = ZonaSerializer
    filter_backends = [filters.SearchFilter]
    search_fields = ['codigo','name']

    @action(detail=False, methods=['post'])
    def importar_manzanas(self, request):

        archivo = request.FILES.get('file')

        if not archivo:
            return Response(
                {'error': 'Debe subir un archivo Excel'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:

            df = pd.read_excel(archivo)

            # convertir a numérico
            df['cr3_num'] = pd.to_numeric(df['cr3'], errors='coerce')
            df['cr4_num'] = pd.to_numeric(df['cr4'], errors='coerce')

            # ordenar primero por zona luego por manzana
            df = df.sort_values(
                by=['cr3_num', 'cr4_num'],
                ascending=[True, True]
            )

            total = 0

            for _, row in df.iterrows():

                zona_codigo = clean_value(row['cr3'])
                manzana_codigo = clean_value(row['cr4'])

                try:
                    zona = Zona.objects.get(codigo=zona_codigo)

                    _, created = Manzana.objects.get_or_create(
                        zona=zona,
                        codigo=manzana_codigo
                    )

                    if created:
                        total += 1

                except Zona.DoesNotExist:
                    continue

            return Response({
                'message': 'Importación completada',
                'manzanas_creadas': total
            })

        except Exception as e:

            return Response(
                {'error': str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=False, methods=["get"])
    def with_blocks(self, request):

        zonas = (
            Zona.objects
            .prefetch_related(
                "manzanas",
                Prefetch(
                    "categories",
                    queryset=CategoryZone.objects.prefetch_related("included_blocks")
                )
            )
            .order_by("id")
        )

        serializer = ZonaWithBlocksSerializer(
            zonas,
            many=True
        )

        return Response(serializer.data)

class ManzanaViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = Manzana.objects.all().order_by('id')
    serializer_class = ManzanaSerializer
    pagination_class = CustomPagination

    @action(detail=False, methods=['get'])
    def por_zona(self, request):

        zona_id = request.query_params.get('zona')

        queryset = Manzana.objects.filter(zona_id=zona_id).values('id', 'codigo')

        return Response(queryset)

DECIMAL_FIELD = DecimalField(max_digits=10, decimal_places=2)

class CategoryZoneViewSet(TenantSafeMixin, viewsets.ModelViewSet):

    queryset = CategoryZone.objects.all().order_by('id')
    serializer_class = CategoryZoneSerializer

    @transaction.atomic
    def create(self, request):

        CategoryZoneBlock.objects.all().delete()
        CategoryZone.objects.all().delete()

        for item in request.data:

            category_zone = CategoryZone.objects.create(
                zone_id=item["zone"],
                category_id=item["category"],
                apply_all=item.get("apply_all", True)
            )

            CategoryZoneBlock.objects.bulk_create(
                [
                    CategoryZoneBlock(
                        category_zone=category_zone,
                        block_id=block,
                    )
                    for block in item.get("blocks", [])
                ]
            )

        return Response(
            {"detail": "Configuración guardada correctamente."},
            status=status.HTTP_201_CREATED,
        )
    
class CustomerViewSet(TenantSafeMixin, GlobalPermissionMixin, viewsets.ModelViewSet):
  
    serializer_class = CustomerSerializer
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend,filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['codigo', 'full_name', 'number']
    filterset_fields = ['codigo','zona','calle','state','has_meter']  
    ordering_fields = ['total_debt','codigo']  # 👈 habilitamos orden
  
    def get_queryset(self):

        queryset = Customer.objects.filter(
            status=True
        ).with_total_debt()

        # ============================================================
        # BUSCAR POR CÓDIGO DE MEDIDOR
        # ============================================================

        meter_code = self.request.query_params.get('meter_code')

        if meter_code:
            queryset = queryset.filter(
                meterassignment__meter__code__icontains=meter_code
            ).distinct()

        # ============================================================
        # ORDENAMIENTO
        # ============================================================

        if self.request.tenant.schema_name == "chilca":
            queryset = queryset.annotate(
                mz_number=Cast(
                    "manzana__codigo",
                    IntegerField()
                )
            ).order_by(
                "sector",
                "mz_number",
            )
        else:
            queryset = queryset.order_by("-codigo")

        return queryset

    def create(self, request, *args, **kwargs):

        data = request.data
        tenant = request.tenant.schema_name

        code_number = 10
        next_code_fixed = "0000000001"

        if tenant == 'pangoa' or tenant == 'chilca' or tenant == 'demo':

           code_number = 5
           next_code_fixed = "00001"

        elif tenant == 'sanmarcos':

           code_number = 8
           next_code_fixed = "00000001"
        
        try:

            with transaction.atomic():
                # Obtener último código y sumar 1

                last_code = Customer.objects.aggregate(max_code=Max('codigo'))['max_code']

                if last_code:

                    next_code = str(int(last_code) + 1).zfill(code_number)

                else:

                    next_code = next_code_fixed

                # Asignar el nuevo código al cliente
                data['codigo'] = next_code

                customer_serializer = CustomerSerializer(data=data)
                customer_serializer.is_valid(raise_exception=True)
                customer = customer_serializer.save()

                return Response(CustomerSerializer(customer).data, status=status.HTTP_201_CREATED)

        except Exception as e:

            return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
  
    def update(self, request, *args, **kwargs):

        self.required_action = "edit"
        self.check_global_permission(request)

        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):

        # Validar permiso global para eliminar
        self.required_action = "delete"
        self.check_global_permission(request)

        return super().destroy(request, *args, **kwargs)

    @action(detail=False, methods=['get'])
    def next_codigo(self, request):
        last = Customer.objects.aggregate(max_codigo=Max('codigo'))

        if last['max_codigo']:
            next_num = int(last['max_codigo']) + 1
        else:
            next_num = 1

        codigo = str(next_num).zfill(5)

        return Response({"codigo": codigo})

    @action(detail=False, methods=['get'])
    def supply_number(self, request):
        last = Customer.objects.aggregate(max_codigo=Max('supply_number'))

        if last['max_codigo']:
            next_num = int(last['max_codigo']) + 1
        else:
            next_num = 1

        codigo = str(next_num).zfill(5)

        return Response({"supply_number": codigo})

    @action(detail=False, methods=["get"], url_path="by-code")
    def by_code_and_dni(self, request):
        codigo = request.query_params.get("codigo")
        # dni = request.query_params.get("dni")
        #  or not dni
        if not codigo:
            return Response(
                {"error": "Debe proporcionar codigo de suministro"},
                status=status.HTTP_400_BAD_REQUEST
            )
        # , number=dni
        try:
            customer = Customer.objects.get(codigo=codigo)
        except Customer.DoesNotExist:
            return Response(
                {"error": "Cliente no encontrado"},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = CustomerWithDebtsSerializer(customer)
        return Response(serializer.data)

    @action(detail=False, methods=["get"], url_path="report/debt")
    def report(self, request):

        start_raw = request.query_params.get("start_date")
        end_raw = request.query_params.get("end_date")

        start_date = parse_date(start_raw) if start_raw else None
        end_date = parse_date(end_raw) if end_raw else None

        # Rechazar fechas con formato inválido
        if start_raw and start_date is None:
            return Response(
                {"message": "La fecha de inicio no es válida. Usa el formato YYYY-MM-DD."},
                status=400,
            )

        if end_raw and end_date is None:
            return Response(
                {"message": "La fecha de fin no es válida. Usa el formato YYYY-MM-DD."},
                status=400,
            )

        if start_date and end_date and start_date > end_date:
            return Response(
                {"message": "La fecha de inicio no puede ser posterior a la fecha de fin."},
                status=400,
            )

        # Deudas pendientes
        debts = Debt.objects.filter(paid=False)

        # Ambos filtros son inclusivos.
        if start_date:
            debts = debts.filter(period__gte=start_date)

        if end_date:
            debts = debts.filter(period__lte=end_date)

        # Continúa aquí con la agrupación y generación del Excel:
        debt_summary = (
            debts
            .values("customer_id")
            .annotate(
                total=Sum("amount"),
                min_period=Min("period"),
                max_period=Max("period"),
            )
            .order_by("customer_id")
        )


        debt_map = {
            item["customer_id"]: item
            for item in debt_summary
        }

        customer_ids = list(debt_map.keys())

        if not customer_ids:
            return Response(
                {"message": "No existen deudas pendientes para el período seleccionado."},
                status=404
            )

        # =====================================================
        # OBTENER CLIENTES
        # =====================================================

        customers = (
            Customer.objects
            .filter(id__in=customer_ids)
            .select_related(
                "category",
                "manzana",
            )
            .prefetch_related(
                Prefetch(
                    "meterassignment_set",
                    queryset=(
                        MeterAssignment.objects
                        .filter(is_active=True)
                        .select_related("meter")
                    ),
                    to_attr="active_meter_assignments"
                )
            )
            .order_by("id")
        )

        # Mantener tu comportamiento actual
        customers = customers[1:]

        # =====================================================
        # CONSTRUIR FILAS DEL EXCEL
        # =====================================================

        rows = []
        total_general = Decimal("0.00")

        for customer in customers:

            summary = debt_map.get(customer.id)

            if not summary:
                continue

            total = summary["total"] or Decimal("0.00")
            total_general += total

            # Medidor activo
            assignment = (
                customer.active_meter_assignments[0]
                if customer.active_meter_assignments
                else None
            )

            meter_code = (
                assignment.meter.code
                if assignment and assignment.meter
                else "-"
            )

            # Período de deuda
            min_period = summary["min_period"]
            max_period = summary["max_period"]

            if min_period and max_period:
                periodo = (
                    f"{min_period.strftime('%Y-%m')} - "
                    f"{max_period.strftime('%Y-%m')}"
                )
            else:
                periodo = "-"

            # Dirección y catastro
            address = customer.address or "-"
            sector = customer.sector or "-"

            manzana = (
                customer.manzana.codigo
                if customer.manzana
                else "-"
            )

            predio = customer.predio or "-"

            catastro = f"5 5 {sector} {manzana} {predio}"

            rows.append({
                "Código": customer.codigo or "-",
                "Cliente": customer.full_name,
                "Categoría": (
                    customer.category.name
                    if customer.category
                    else "-"
                ),
                "Dirección": address,
                "Catastro": catastro,
                "Medidor": meter_code,
                "Periodo": periodo,
                "Total (S/)": float(total),
            })

        # =====================================================
        # DATAFRAME
        # =====================================================

        columns = [
            "Código",
            "Cliente",
            "Categoría",
            "Dirección",
            "Catastro",
            "Medidor",
            "Periodo",
            "Total (S/)",
        ]

        df = pd.DataFrame(rows, columns=columns)

        # =====================================================
        # FILA TOTAL GENERAL
        # =====================================================

        total_row = pd.DataFrame([{
            "Código": "",
            "Cliente": "",
            "Categoría": "",
            "Dirección": "",
            "Catastro": "",
            "Medidor": "",
            "Periodo": "TOTAL GENERAL",
            "Total (S/)": float(total_general),
        }])

        df = pd.concat(
            [df, total_row],
            ignore_index=True
        )

        # =====================================================
        # GENERAR EXCEL
        # =====================================================

        if start_date and end_date:
            filename = f"reporte_deudas_{start_date}_{end_date}.xlsx"
        elif end_date:
            filename = f"reporte_deudas_hasta_{end_date}.xlsx"
        elif start_date:
            filename = f"reporte_deudas_desde_{start_date}.xlsx"
        else:
            filename = "reporte_global_deudas.xlsx"

        response = HttpResponse(
            content_type=(
                "application/vnd.openxmlformats-officedocument"
                ".spreadsheetml.sheet"
            )
        )

        response["Content-Disposition"] = (
            f'attachment; filename="{filename}"'
        )

        with pd.ExcelWriter(
            response,
            engine="openpyxl"
        ) as writer:

            df.to_excel(
                writer,
                index=False,
                sheet_name="Deudas"
            )

            worksheet = writer.sheets["Deudas"]

            # Ancho de columnas
            widths = {
                "A": 15,
                "B": 35,
                "C": 20,
                "D": 50,
                "E": 20,
                "F": 15,
                "G": 25,
                "H": 18,
            }

            for column, width in widths.items():
                worksheet.column_dimensions[column].width = width

            # Congelar encabezado
            worksheet.freeze_panes = "A2"

            # Autofiltro
            worksheet.auto_filter.ref = worksheet.dimensions

            # Formato monetario de la columna H
            for cell in worksheet["H"][1:]:
                cell.number_format = '"S/ " #,##0.00'

        return response

    @action(detail=True, methods=['get'], url_path='report/debt-history')
    def report_debt_history(self, request, pk=None, **kwargs):

        customer = self.get_object()

        ####################################################
        # DEUDAS
        ####################################################

        debts = customer.debts.filter(
            is_refinanced=False
        ).order_by('period')

        debts_by_year = defaultdict(list)

        for debt in debts:
            debts_by_year[
                debt.period.year
            ].append(debt)

        ####################################################
        # REFINANCIAMIENTOS
        ####################################################

        refinancings = DebtRefinancing.objects.filter(
            customer=customer
        ).prefetch_related('installment_details')

        ####################################################
        # TOTALES DEUDAS
        ####################################################

        ####################################################
        # TOTALES DEUDAS
        ####################################################

        total_debt = (
            debts.aggregate(
                total=Sum('amount')
            )['total']
            or 0
        )

        total_paid = (
            debts.filter(
                paid=True
            ).aggregate(
                total=Sum('amount')
            )['total']
            or 0
        )

        total_pending = (
            debts.filter(
                paid=False
            ).aggregate(
                total=Sum('amount')
            )['total']
            or 0
        )

        ####################################################
        # TOTALES REFINANCIAMIENTO
        ####################################################

        total_refinanced = (
            refinancings.aggregate(
                total=Sum('total_amount_with_interest')
            )['total']
            or 0
        )

        total_refinancing_paid = (
            RefinancingInstallment.objects.filter(
                refinancing__customer=customer,
                paid=True
            ).aggregate(
                total=Sum('total_amount')
            )['total']
            or 0
        )

        total_refinancing_pending = (
            RefinancingInstallment.objects.filter(
                refinancing__customer=customer,
                paid=False
            ).aggregate(
                total=Sum('total_amount')
            )['total']
            or 0
        )

        total_full_paid = total_paid + total_refinancing_paid

        ####################################################
        # TEMPLATE
        ####################################################

        meter_assignment = MeterAssignment.objects.filter(
            customer=customer,
            is_active=True
        ).select_related('meter').first()

        water_meter = meter_assignment.meter.code if meter_assignment else None

        html_string = render_to_string(

            'customer/customer_debt_history.html',

            {

                'customer': customer,

                'debts_by_year': dict(
                    sorted(debts_by_year.items())
                ),

                'refinancings': refinancings,

                'total_debt': total_debt,

                'total_paid': total_paid,

                'total_pending': total_pending,

                'total_refinanced': total_refinanced,

                'total_refinancing_paid':  total_refinancing_paid,

                'total_refinancing_pending': total_refinancing_pending,

                'today': datetime.now(),
                'total_full_paid' : total_full_paid,
                'water_meter': water_meter,

            }

        )

        pdf = HTML(
            string=html_string
        ).write_pdf()

        filename = (
            f"Historial_"
            f"{customer.full_name.replace(' ', '_')}.pdf"
        )

        response = HttpResponse(
            pdf,
            content_type='application/pdf'
        )

        response[
            'Content-Disposition'
        ] = f'inline; filename="{filename}"'

        return response

    @action(detail=False, methods=['get'])
    def export_template(self, request):

        year = int(request.GET.get("year", date.today().year))
        customers = get_full_catastral_queryset()
        wb = Workbook()
        ws = wb.active
        ws.title = f"PADRON GENERAL {year}"

        months = [
            "Enero",
            "Febrero",
            "Marzo",
            "Abril",
            "Mayo",
            "Junio",
            "Julio",
            "Agosto",
            "Septiembre",
            "Octubre",
            "Noviembre",
            "Diciembre",
        ]

        headers = [
            "Código",
            "Cliente",
            "Estado",
            "Observación",
            "Medidor",
            "Dirección",
            "CR1",
            "CR2",
            "CR3",
            "CR4",
            "CR5",
        ] + months

        # Encabezados
        for col_num, header in enumerate(headers, 1):

            cell = ws.cell(row=1, column=col_num)
            cell.value = header
            cell.font = Font(bold=True)


        row = 2

        for customer in customers:

            ws.cell(row=row, column=1, value=customer.codigo)

            ws.cell(row=row, column=2, value=customer.full_name)

            ws.cell(
                row=row,
                column=3,
                value=customer.get_state_display()
            )

            ws.cell(
                row=row,
                column=4,
                value=customer.observation or ""
            )

            # 👇 ahora sale del annotate
            ws.cell(
                row=row,
                column=5,
                value=customer.meter_code or ""
            )

            ws.cell(
                row=row,
                column=6,
                value=customer.address
            )

            # Catastro
            ws.cell(row=row, column=7, value=customer.provincia)
            ws.cell(row=row, column=8, value=customer.distrito)
            ws.cell(row=row, column=9, value=customer.sector)
            ws.cell(row=row, column=10, value=customer.manzana.codigo if customer.manzana else '')
            ws.cell(row=row, column=11, value=customer.predio)

            readings = customer.readings.filter(
                period__year=year
            )

            readings_map = {
                r.period.month: r.current_reading
                for r in readings
            }

            # meses empiezan en columna 12
            for month in range(1, 13):

                value = readings_map.get(month, "")

                ws.cell(
                    row=row,
                    column=month + 11,
                    value=float(value) if value else ""
                )

            row += 1

        # Ajustar tamaño columnas
        for column_cells in ws.columns:

            length = max(len(str(cell.value or "")) for cell in column_cells)

            ws.column_dimensions[
                column_cells[0].column_letter
            ].width = length + 5

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )

        response[
            'Content-Disposition'
        ] = f'attachment; filename="lecturas_{year}.xlsx"'

        wb.save(response)

        return response

    @action(detail=True, methods=['get'],url_path='refinancings')
    def refinancings(self, request, pk=None):

        customer = self.get_object()

        queryset = DebtRefinancing.objects.filter(
            customer=customer
        ).prefetch_related(

            'details__debt',

            Prefetch(
                'installment_details',
                queryset=RefinancingInstallment.objects.order_by('number')
            )

        ).order_by('-created_at')

        serializer = DebtRefinancingSerializer(
            queryset,
            many=True
        )

        return Response(serializer.data)

    @action(detail=False, methods=['post'])
    def import_excel_readings(self, request):

        file = request.FILES.get('file')

        if not file:
            return Response({
                'error': 'No se proporcionó un archivo.'
            }, status=400)

        # ==========================================
        # LEER EXCEL
        # ==========================================
        try:

            df = pd.read_excel(
                file,
                sheet_name=0,
                engine='openpyxl'
            )

        except Exception as e:

            return Response({
                'error': f'Error al leer el archivo: {str(e)}'
            }, status=400)

        # ==========================================
        # LIMPIAR COLUMNAS
        # ==========================================
        df.columns = df.columns.str.strip().str.upper()

        created = 0
        skipped = 0

        # ==========================================
        # RECORRER FILAS
        # ==========================================
        for _, row in df.iterrows():

            # ==========================================
            # CODIGO CLIENTE
            # ==========================================
            codigo = str(
                clean_value(row.get('SUMINISTRO'))
            ).strip()

            observation = clean_value(
                row.get('OBSERVACIONES')
            )

            observation = observation.strip() if observation else None
        
            if not codigo:
                skipped += 1
                continue
            
            # ==========================================
            # CLIENTE
            # ==========================================
            customer = Customer.objects.filter(
                codigo=codigo,
                state='active'
            ).first()

            
            if not customer:
                skipped += 1
                continue

      
            customer.observation = observation
            customer.save()

            # ==========================================
            # MEDIDOR ACTIVO
            # ==========================================
            assignment = MeterAssignment.objects.filter(
                customer=customer
            ).first()

    
            if not assignment or not assignment.meter:
                skipped += 1
                continue

            meter = assignment.meter

            # ==========================================
            # LECTURA DE MAYO
            # ==========================================
            current_reading = to_decimal_or_none(
                row.get('LEC. JUNIO')
            )

            print(current_reading)
            if current_reading is None:
                skipped += 1
                continue

            print('si', current_reading)

            # ==========================================
            # PERIODO
            # ==========================================
            period_date = date(2026, 6, 1)

            # ==========================================
            # VALIDAR SI YA EXISTE
            # ==========================================
            exists = Reading.objects.filter(
                customer=customer,
                period=period_date
            ).exists()

            if exists:

                print(
                    f"YA EXISTE -> {customer.codigo}"
                )

                skipped += 1
                continue

            # ==========================================
            # OBTENER ULTIMA LECTURA
            # ==========================================
            last_reading = Reading.objects.filter(
                customer=customer
            ).order_by('-period').first()

            # ==========================================
            # CALCULAR CONSUMO
            # ==========================================
            if last_reading:

                prev_value = last_reading.current_reading

                consumption = (
                    current_reading - prev_value
                )

                # evitar negativos
                if consumption < 0:
                    consumption = Decimal('0.000')

            else:

                # primera lectura histórica
                prev_value = current_reading
                consumption = Decimal('0.000')

   
            try:

                with transaction.atomic():

                    # ==========================================
                    # CREAR LECTURA
                    # ==========================================
                    reading = Reading.objects.create(
                        customer=customer,
                        meter=meter,

                        period=period_date,

                        current_reading=current_reading,
                        previous_reading=prev_value,
                        consumption=consumption,

                        status='normal',
                        has_meter=True,
                        observation=observation
                    )

                    created += 1

                    print(
                        f"CREADO -> "
                        f"{customer.codigo} | "
                        f"Anterior: {prev_value} | "
                        f"Actual: {current_reading} | "
                        f"Consumo: {consumption}"
                    )

            except IntegrityError:

                print(
                    f"DUPLICADO -> "
                    f"{customer.codigo}"
                )

                skipped += 1

            except Exception as e:

                print(
                    f"ERROR -> "
                    f"{customer.codigo} -> {str(e)}"
                )

                skipped += 1

        return Response({
            "message": "Importación completada",
            "readings_created": created,
            "skipped": skipped
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'],  url_path='contrato-saneamiento')
    def contrato_saneamiento(self, request, pk=None):

        customer = self.get_object()

        context = {
            'customer': customer,
        }

        template = get_template(
            'customer/contrato_saneamiento.html'
        )

        html_string = template.render(context)

        pdf_buffer = io.BytesIO()

        HTML(
            string=html_string,
            base_url=request.build_absolute_uri()
        ).write_pdf(pdf_buffer)

        file_name = f"contrato_saneamiento_{customer.pk}.pdf"

        pdf_buffer.seek(0)

        response = HttpResponse(
            pdf_buffer.read(),
            content_type="application/pdf"
        )

        response["Content-Disposition"] = (
            f'inline; filename="{file_name}"'
        )

        return response

class CashBoxViewSet(TenantSafeMixin,viewsets.ModelViewSet):
    
    queryset = CashBox.objects.all()
    serializer_class = CashBoxSerializer

    @action(detail=True, methods=["post"], url_path='close-cash')
    def confirm_daily_report(self, request, pk=None):
        cashbox = self.get_object()
        date = request.data.get("date") or str(localdate())

        report = generate_daily_report(cashbox, date)
        report.confirmed = True
        report.save()

        return Response({"message": f"Caja del {report.date} confirmada", "closing_balance": report.closing_balance})

    @action(detail=True, methods=["get"])
    def report_concept(self, request, pk=None, **kwargs):
        
        cashbox = self.get_object()
        user = User.objects.filter(id=cashbox.user_id).first()

        start_date = request.query_params.get("start_date")
        end_date = request.query_params.get("end_date")

        # Parsear las fechas opcionales.
        try:
            start = (
                datetime.strptime(start_date, "%Y-%m-%d").date()
                if start_date
                else None
            )
            end = (
                datetime.strptime(end_date, "%Y-%m-%d").date()
                if end_date
                else None
            )
        except ValueError:
            return Response(
                {"error": "Formato de fecha inválido (use YYYY-MM-DD)"},
                status=400,
            )

        if start and end and start > end:
            return Response(
                {"error": "La fecha de inicio no puede ser posterior a la fecha fin"},
                status=400,
            )

        # Reporte global si no se envían fechas.
        movimientos = cashbox.movements.all()
        egresos = cashbox.outflows.all()
        payments = cashbox.payments.select_related("invoice").all()

        # Aplicar cada fecha de forma independiente:
        # - Solo inicio: desde esa fecha en adelante.
        # - Solo fin: hasta esa fecha.
        # - Ambas: dentro del rango.
        if start:
            movimientos = movimientos.filter(created_at__date__gte=start)
            egresos = egresos.filter(created_at__date__gte=start)
            payments = payments.filter(created_at__date__gte=start)

        if end:
            movimientos = movimientos.filter(created_at__date__lte=end)
            egresos = egresos.filter(created_at__date__lte=end)
            payments = payments.filter(created_at__date__lte=end)

        if start and end:
            reporte_tipo = f"Reporte entre {start} y {end}"
        elif start:
            reporte_tipo = f"Reporte desde {start}"
        elif end:
            reporte_tipo = f"Reporte hasta {end}"
        else:
            reporte_tipo = "Reporte global"

        # Excluir movimientos asociados a facturas anuladas.
        movimientos_validos = movimientos.exclude(
            invoice_payment__invoice__status="cancelled"
        )

        payments_validos = payments.exclude(invoice__status="cancelled")

        # Agrupar los movimientos por concepto en la base de datos.
        conceptos_data = list(
            movimientos_validos
            .values("concept__name")
            .annotate(total=Sum("total"))
            .order_by("concept__name")
        )

        # Formato esperado por la plantilla.
        conceptos = [
            {
                "concepto": fila["concept__name"] or "Sin concepto",
                "total": fila["total"] or Decimal("0.00"),
            }
            for fila in conceptos_data
        ]

        total_general = sum(
            (item["total"] for item in conceptos),
            Decimal("0.00"),
        )

        # Agrupar pagos por el código del método de pago.
        pagos_agrupados = list(
            payments_validos
            .values("method")
            .annotate(total=Sum("total"))
            .order_by("method")
        )

        metodos = [
            {
                "metodo": dict(InvoicePayment.PAYMENT_METHODS).get(
                    fila["method"],
                    fila["method"] or "Desconocido",
                ),
                "total": fila["total"] or Decimal("0.00"),
            }
            for fila in pagos_agrupados
        ]

        total_metodos = sum(
            (item["total"] for item in metodos),
            Decimal("0.00"),
        )

        # Egresos también se filtran por fecha. Se incluye su total por si la
        # plantilla necesita mostrarlo.
        total_egresos = (
            egresos.aggregate(total=Sum("total"))["total"]
            or Decimal("0.00")
        )

        html_string = render_to_string(
            "reports/caja/concept.html",
            {
                "cashbox": cashbox,
                "user": user,
                "conceptos": conceptos,
                "total_general": total_general,
                "total_metodos": total_metodos,
                "reporte_tipo": reporte_tipo,
                "metodos": metodos,
                "total_egresos": total_egresos,
                "report": cashbox,
            },
        )

        pdf = HTML(string=html_string).write_pdf()

        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = (
            f'inline; filename="reporte_caja_{cashbox.id}.pdf"'
        )
        return response

    @action(detail=True, methods=["get"])
    def report(self, request, pk=None, **kwargs):
        cashbox = self.get_object()
        date_param = request.query_params.get("date")

        # Recibe ?date=YYYY-MM-DD. Si falta, usa la fecha actual.
        try:
            fecha = (
                datetime.strptime(date_param, "%Y-%m-%d").date()
                if date_param
                else localdate()
            )
        except ValueError:
            return Response(
                {"error": "Formato de fecha inválido (use YYYY-MM-DD)"},
                status=400,
            )

        PERIOD_CONCEPTS = {
            "price_water",
            "price_sewer",
            "price_fixed_charge",
        }

        movimientos = (
            cashbox.movements
            .filter(created_at__date=fecha)
            .select_related(
                "concept",
                "invoice_payment__invoice__customer",
            )
            .prefetch_related(
                "invoice_payment__invoice__invoice_debts__debt",
            )
            .order_by("concept__name")
        )

        # Agrupar movimientos por concepto y factura.
        conceptos_dict = defaultdict(list)

        for mov in movimientos:
            nombre_concepto = (
                mov.concept.name if mov.concept else "Sin concepto"
            )
            conceptos_dict[nombre_concepto].append(mov)

        conceptos_data = []

        for nombre_concepto, movs in conceptos_dict.items():
            facturas_dict = {}

            for mov in movs:
                invoice_payment = mov.invoice_payment
                invoice = invoice_payment.invoice if invoice_payment else None

                if not invoice or invoice.status == "cancelled":
                    continue

                if invoice.id not in facturas_dict:
                    customer = invoice.customer

                    facturas_dict[invoice.id] = {
                        "code": invoice.code or "",
                        "number_reference": invoice.number_reference or "",
                        "date": invoice.date,
                        "cliente": customer.full_name if customer else "",
                        "cliente_codigo": customer.codigo if customer else "",
                        "direccion": customer.address if customer else "",
                        "total": Decimal("0.00"),
                        "periodo": "",
                    }

                    # Precargar y calcular períodos para los conceptos indicados.
                    if (
                        mov.concept
                        and mov.concept.system_key in PERIOD_CONCEPTS
                    ):
                        periodos = sorted(
                            deuda_factura.debt.period
                            for deuda_factura in invoice.invoice_debts.all()
                            if deuda_factura.debt
                        )

                        if periodos:
                            primer_periodo = format_period(periodos[0])
                            ultimo_periodo = format_period(periodos[-1])

                            facturas_dict[invoice.id]["periodo"] = (
                                primer_periodo
                                if len(periodos) == 1
                                else f"{primer_periodo} - {ultimo_periodo}"
                            )

                facturas_dict[invoice.id]["total"] += Decimal(
                    str(mov.total or 0)
                )

            facturas = sorted(
                facturas_dict.values(),
                key=lambda factura: factura["code"],
            )

            if facturas:
                total_concepto = sum(
                    (factura["total"] for factura in facturas),
                    Decimal("0.00"),
                )
                conceptos_data.append({
                    "concepto": nombre_concepto,
                    "facturas": facturas,
                    "total": total_concepto,
                })

        total_general = sum(
            (concepto["total"] for concepto in conceptos_data),
            Decimal("0.00"),
        )

        # Resumen de pagos por método para la misma fecha.
        payments = (
            cashbox.payments
            .filter(created_at__date=fecha)
            .exclude(invoice__status="cancelled")
        )

        totales_por_metodo = defaultdict(lambda: Decimal("0.00"))

        for payment in payments:
            totales_por_metodo[payment.method] += Decimal(
                str(payment.total or 0)
            )

        nombres_metodos = dict(InvoicePayment.PAYMENT_METHODS)

        metodos_data = [
            {
                "metodo": nombres_metodos.get(
                    metodo,
                    metodo or "Desconocido",
                ),
                "total": total,
            }
            for metodo, total in sorted(
                totales_por_metodo.items(),
                key=lambda item: str(item[0]),
            )
        ]

        total_metodos = sum(
            (item["total"] for item in metodos_data),
            Decimal("0.00"),
        )

        # Crear el Excel.
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Reporte diario"

        title_fill = PatternFill("solid", fgColor="1F4E78")
        section_fill = PatternFill("solid", fgColor="D9EAF7")
        subtotal_fill = PatternFill("solid", fgColor="E2F0D9")
        white_bold = Font(color="FFFFFF", bold=True)
        bold = Font(bold=True)

        # Cabecera del reporte.
        sheet.append([f"Reporte diario - {fecha}"])
        sheet["A1"].font = Font(size=16, bold=True, color="FFFFFF")
        sheet["A1"].fill = title_fill
        sheet.merge_cells("A1:F1")

        sheet.append([f"Caja Nº {cashbox.id}"])
        sheet.append([])

        # Detalle agrupado por concepto.
        sheet.append([
            "Concepto",
            "Código factura",
            "Referencia",
            "Fecha",
            "Código cliente",
            "Cliente",
            "Dirección",
            "Período(s)",
            "Total",
        ])

        header_row = sheet.max_row
        for cell in sheet[header_row]:
            cell.font = white_bold
            cell.fill = title_fill
            cell.alignment = Alignment(horizontal="center")

        for concepto in conceptos_data:
            sheet.append([concepto["concepto"]])
            section_row = sheet.max_row
            sheet.cell(section_row, 1).font = bold
            sheet.cell(section_row, 1).fill = section_fill
            sheet.merge_cells(
                start_row=section_row,
                start_column=1,
                end_row=section_row,
                end_column=9,
            )

            for factura in concepto["facturas"]:
                sheet.append([
                    concepto["concepto"],
                    factura["code"],
                    factura["number_reference"],
                    factura["date"],
                    factura["cliente_codigo"],
                    factura["cliente"],
                    factura["direccion"],
                    factura["periodo"] or "-",
                    float(factura["total"]),
                ])

                # Mostrar fechas como fechas de Excel y totales como números.
                sheet.cell(sheet.max_row, 4).number_format = "dd/mm/yyyy"
                sheet.cell(sheet.max_row, 9).number_format = '"S/ " #,##0.00'

            sheet.append([
                f"Subtotal {concepto['concepto']}",
                None, None, None, None, None, None, None,
                float(concepto["total"]),
            ])
            subtotal_row = sheet.max_row

            for cell in sheet[subtotal_row]:
                cell.font = bold
                cell.fill = subtotal_fill

            sheet.cell(subtotal_row, 9).number_format = '"S/ " #,##0.00'

        sheet.append([
            "TOTAL GENERAL",
            None, None, None, None, None, None, None,
            float(total_general),
        ])
        total_row = sheet.max_row

        for cell in sheet[total_row]:
            cell.font = bold
            cell.fill = title_fill
            cell.font = white_bold

        sheet.cell(total_row, 9).number_format = '"S/ " #,##0.00'

        # Resumen por método de pago.
        sheet.append([])
        sheet.append(["Resumen por método de pago"])
        methods_title_row = sheet.max_row
        sheet.cell(methods_title_row, 1).font = bold
        sheet.cell(methods_title_row, 1).fill = section_fill
        sheet.merge_cells(
            start_row=methods_title_row,
            start_column=1,
            end_row=methods_title_row,
            end_column=2,
        )

        sheet.append(["Método", "Total"])
        methods_header_row = sheet.max_row
        for cell in sheet[methods_header_row]:
            cell.font = white_bold
            cell.fill = title_fill

        for metodo in metodos_data:
            sheet.append([metodo["metodo"], float(metodo["total"])])
            sheet.cell(sheet.max_row, 2).number_format = '"S/ " #,##0.00'

        sheet.append(["Total por métodos de pago", float(total_metodos)])
        methods_total_row = sheet.max_row
        for cell in sheet[methods_total_row]:
            cell.font = bold
            cell.fill = subtotal_fill
        sheet.cell(methods_total_row, 2).number_format = '"S/ " #,##0.00'

        # Datos de la caja.
        sheet.append([])
        sheet.append(["Resumen de caja"])

        cash_title_row = sheet.max_row
        sheet.cell(cash_title_row, 1).font = bold
        sheet.cell(cash_title_row, 1).fill = section_fill
        sheet.merge_cells(
            start_row=cash_title_row,
            start_column=1,
            end_row=cash_title_row,
            end_column=2,
        )

        sheet.append([
            "Saldo inicial",
            float(cashbox.opening_balance or 0),
        ])
        sheet.append([
            "Saldo final",
            float(cashbox.closing_balance or 0),
        ])

        for row in range(cash_title_row + 1, sheet.max_row + 1):
            sheet.cell(row, 2).number_format = '"S/ " #,##0.00'

        # Formato general y anchos de columna.
        widths = {
            1: 28,
            2: 18,
            3: 18,
            4: 14,
            5: 16,
            6: 32,
            7: 36,
            8: 24,
            9: 16,
        }

        for column, width in widths.items():
            sheet.column_dimensions[get_column_letter(column)].width = width

        sheet.freeze_panes = "A5"
        sheet.auto_filter.ref = f"A4:I{header_row if header_row > 4 else sheet.max_row}"

        # Descargar el libro como archivo Excel.
        output = io.BytesIO()
        workbook.save(output)
        output.seek(0)

        response = HttpResponse(
            output.getvalue(),
            content_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
        )
        response["Content-Disposition"] = (
            f'attachment; filename="reporte_caja_{cashbox.id}_{fecha}.xlsx"'
        )
        return response

class DailyCashReportViewSet(TenantSafeMixin,viewsets.ModelViewSet):
    
    queryset = DailyCashReport.objects.all().order_by('-date')
    serializer_class = DailyCashReportSerializer

    @action(detail=True, methods=["get"])
    def report(self, request, pk=None, **kwargs):

        daily_cash = self.get_object()

        cashbox = daily_cash.cashbox
        user = User.objects.filter(id=cashbox.user_id).first()
        fecha = daily_cash.date

        movimientos = cashbox.movements.filter(created_at__date=fecha)
        reporte_tipo = f"Reporte - {fecha}"

        # ==========================
        # AGRUPACIÓN POR CONCEPTO
        # ==========================
        conceptos_dict = defaultdict(list)

        PERIOD_CONCEPTS = {
            "price_water",
            "price_sewer",
            "price_fixed_charge",
        }

        for mov in movimientos.select_related("concept", "invoice_payment__invoice__customer"):
            concepto = mov.concept.name
            conceptos_dict[concepto].append(mov)

        conceptos_data = []

        for concepto, movs in conceptos_dict.items():
            facturas_dict = {}

            for m in movs:
                inv = m.invoice_payment.invoice if m.invoice_payment else None

                if not inv or inv.status == "cancelled":
                    continue  # ignoramos facturas anuladas

                key = inv.id
                if key not in facturas_dict:
                    facturas_dict[key] = {
                        "code": inv.code,
                        "number_reference" : inv.number_reference,
                        "date": inv.date,
                        "cliente": inv.customer.full_name,
                        "cliente_codigo": inv.customer.codigo,
                        "direccion": inv.customer.address,
                        "pagos": defaultdict(float),
                        "total": 0,
                        "periodo": "",  # 👈 string vacío por defecto
                    }

                    # 📌 Solo calcular periodo si el concepto es 001, 002 o 003
                    if m.concept.system_key in PERIOD_CONCEPTS:
                        periodos = list(
                            inv.invoice_debts.select_related("debt")
                            .values_list("debt__period", flat=True)
                        )

                        if periodos:
                            periodos = sorted(periodos)
                            if len(periodos) == 1:
                                facturas_dict[key]["periodo"] = format_period(periodos[0])
                            else:
                                facturas_dict[key]["periodo"] = (
                                    f"{format_period(periodos[0])} - {format_period(periodos[-1])}"
                                )

                metodo = m.invoice_payment.method if m.invoice_payment else "Desconocido"
                facturas_dict[key]["pagos"][metodo] += float(m.total)
                facturas_dict[key]["total"] += float(m.total)

            # Convertir a lista
            facturas_list = []
            total_concepto = 0

            facturas_ordenadas = sorted(
                facturas_dict.values(),
                key=lambda x: x["code"]
            )

            for f in facturas_ordenadas:
                total_concepto += f["total"]
                f["pagos"] = dict(f["pagos"])
                facturas_list.append(f)

            conceptos_data.append({
                "concepto": concepto,
                "total": total_concepto,
                "facturas": facturas_list,
            })

        total_general = sum(c["total"] for c in conceptos_data)

        # Agrupar por método de pago
        metodo_data = []

        payments = cashbox.payments.select_related("invoice")

        payments = payments.filter(
            created_at__date=fecha
        )

        metodo_dict = defaultdict(list)

        for pay in payments:

            if pay.invoice.status == "cancelled":
                continue

            metodo_dict[pay.method].append(pay)

        for metodo, pays in metodo_dict.items():

            total_metodo = sum([p.total for p in pays])

            metodo_data.append({
                "metodo": dict(InvoicePayment.PAYMENT_METHODS).get(metodo, metodo),
                "total": total_metodo,
                "movimientos": pays
            })

        total_metodos = sum([
            m["total"] for m in metodo_data
        ])

        html_string = render_to_string("reports/caja/daily.html", {
            "cashbox": cashbox,
            "user": user,
            "conceptos": conceptos_data,
            "total_general": total_general,
            "total_metodos": total_metodos,
            "reporte_tipo": reporte_tipo,
            "metodos": metodo_data,
            "report": daily_cash,
        })

        pdf = HTML(string=html_string).write_pdf()
        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'filename="reporte_caja_{cashbox.id}.pdf"'
        return response

class WaterMeterViewSet(TenantSafeMixin,viewsets.ModelViewSet):
    
    queryset = WaterMeter.objects.all().order_by('-id')
    serializer_class = WaterMeterSerializer
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend,filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['code']
    filterset_fields = ['status']  

    @action(detail=True, methods=['post'])
    def assign(self, request, pk=None):

        meter = self.get_object()

        if meter.status != 'available':
            return Response({"error": "No disponible"}, status=400)

        customer_id = request.data.get('customer')
        installation_date = request.data.get('installation_date')

        MeterAssignment.objects.create(
            meter=meter,
            customer_id=customer_id,
            installation_date=installation_date
        )

        meter.status = 'installed'
        meter.save()

        serializer = WaterMeterSerializer(meter)

        return Response(
            serializer.data,
            status=status.HTTP_201_CREATED
        )

    @action(detail=True, methods=['post'])
    def remove(self, request, pk=None):

        meter = self.get_object()

        if meter.status != 'installed':
            return Response({"error": "El medidor no está instalado"}, status=400)

        assignment = meter.assignments.filter(is_active=True).first()

        if not assignment:
            return Response({"error": "No hay asignación activa"}, status=400)

        assignment.is_active = False
        assignment.removal_date = request.data.get('removal_date') or date.today()
        assignment.save()

        meter.status = 'removed'
        meter.save()

        return Response({"ok": True})

    @action(detail=True, methods=['post'])
    def mark_damaged(self, request, pk=None):

        meter = self.get_object()

        if meter.status != 'installed':

           return Response({"error": "Solo medidores instalados pueden dañarse"}, status=400)

        assignment = meter.assignments.filter(is_active=True).first()

        if assignment:

           assignment.is_active = True
           assignment.removal_date = date.today()
           assignment.save()

        meter.status = 'damaged'
        meter.save()

        return Response({"ok": True})

    @action(detail=True, methods=['post'])
    def send_to_maintenance(self, request, pk=None):

        meter = self.get_object()

        if meter.status != 'damaged':
            return Response({"error": "Solo medidores dañados"}, status=400)

        meter.status = 'maintenance'
        meter.save()

        return Response({"ok": True})

    @action(detail=True, methods=['post'])
    def release(self, request, pk=None):

        meter = self.get_object()

        if meter.status != 'maintenance':
            return Response({"error": "No está en mantenimiento"}, status=400)

        meter.status = 'installed'
        meter.save()

        return Response({"ok": True})

    @action(detail=True, methods=['post'])
    def return_to_stock(self, request, pk=None):

        return
        meter = self.get_object()

        if meter.status != 'removed':
            return Response({"error": "Solo medidores retirados"}, status=400)

        meter.status = 'available'
        meter.save()

        return Response({"ok": True})

    @action(detail=False, methods=['post'])
    def import_excel(self, request):

        file = request.FILES.get('file')

        if not file:
            return Response(
                {"error": "No se envió ningún archivo."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:

            # Leer Excel
            df = pd.read_excel(file)

            # Validar columna
            if 'codmedidor' not in df.columns:
                return Response(
                    {"error": "La columna 'codmedidor' no existe."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            created = 0
            repeated = []

            for _, row in df.iterrows():

                value = row.get('codmedidor')
                suministro = row.get('SUMINISTRO')

                if pd.isna(value):
                    continue

                code = str(value).strip()

                # ignorar valores
                if code.upper() in ['DIRECTO', 'DESAGUE', 'SIN MEDIDO']:
                    continue

                original_code = code

                # si existe, generar -R1, -R2, etc.
                if WaterMeter.objects.filter(code=code).exists():

                    counter = 1

                    while WaterMeter.objects.filter(
                        code=f"{original_code}-R{counter}"
                    ).exists():
                        counter += 1

                    code = f"{original_code}-R{counter}"

                    repeated.append({
                        "suministro": suministro,
                        "original": original_code,
                        "new_code": code
                    })

                WaterMeter.objects.create(
                    code=code,
                    status='available'
                )

                created += 1

            return Response({
                "message": "Importación completada.",
                "created": created,
                "repeated": repeated
            })

        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=False, methods=['get'])
    def available(self, request):

        meters = WaterMeter.objects.filter(
            status='available'
        ).order_by('code')

        serializer = self.get_serializer(meters, many=True)

        return Response(serializer.data)

class MeterAssignmentViewSet(TenantSafeMixin, viewsets.ModelViewSet):

    serializer_class = MeterAssignmentSerializer
    pagination_class = CustomPagination

    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter
    ]

    search_fields = ['meter__code']
    
    filterset_fields = [
        'customer__codigo',
        'customer__state',
        'customer__zona',
        'customer__manzana',
        'is_active'
    ]

    def get_queryset(self):

        month = self.request.query_params.get('month')

        if not month:
            
           return MeterAssignment.objects.none()

        year, month = map(int, month.split('-'))

        period_date = date(year, month, 1)

        queryset = get_catastral_queryset(period_date)

        # # SOLO MEDIDORES SIN LECTURA
        # if pending == 'si':
        #     queryset = queryset.filter(
        #         has_current_reading=False
        #     )

        return queryset

    @action(detail=False, methods=['get'])
    def export_template(self, request):

        month = request.query_params.get('month')

        if not month:
            return HttpResponse(
                'Debe enviar el parámetro month',
                status=400
            )

        year, month_number = map(int, month.split('-'))

        period_date = date(year, month_number, 1)

        assignments = get_catastral_queryset(period_date)

        wb = Workbook()

        ws = wb.active

        ws.title = f"LECTURAS {month}"

        months = [
            "Enero",
            "Febrero",
            "Marzo",
            "Abril",
            "Mayo",
            "Junio",
            "Julio",
            "Agosto",
            "Septiembre",
            "Octubre",
            "Noviembre",
            "Diciembre",
        ]

        current_month_name = months[month_number - 1]

        headers = [

            "Código",
            "Cliente",
            "Estado",
            "Observación",
            "Medidor",
            "Categoria",
            "Dirección",

            # Catastro
            "CR1",
            "CR2",
            "CR3",
            "CR4",
            "CR5",

            # Lectura anterior
            "Última lectura",
            "Último periodo",

            # Lectura actual
            f"Lectura {current_month_name} {year}",

        ]

        # =========================
        # ESTILOS
        # =========================

        green_fill = PatternFill(
            start_color="C6EFCE",
            end_color="C6EFCE",
            fill_type="solid"
        )

        yellow_fill = PatternFill(
            start_color="FFF3CD",
            end_color="FFF3CD",
            fill_type="solid"
        )

        # =========================
        # HEADERS
        # =========================

        for col_num, header in enumerate(headers, 1):

            cell = ws.cell(row=1, column=col_num)

            cell.value = header

            cell.font = Font(bold=True)

        # =========================
        # DATA
        # =========================

        row = 2

        for assignment in assignments:

            customer = assignment.customer

            meter = assignment.meter

            # Código
            ws.cell(
                row=row,
                column=1,
                value=customer.codigo
            )

            # Cliente
            ws.cell(
                row=row,
                column=2,
                value=customer.full_name
            )

            # Estado
            ws.cell(
                row=row,
                column=3,
                value=customer.get_state_display()
            )

            # Observación
            ws.cell(
                row=row,
                column=4,
                value=customer.observation or ""
            )

            # Medidor
            ws.cell(
                row=row,
                column=5,
                value=meter.code if meter else ""
            )

            # Cate
            ws.cell(
                row=row,
                column=6,
                value = customer.get_category().name if customer else ""
            )

            # Dirección
            ws.cell(
                row=row,
                column=7,
                value=customer.address
            )

            # =========================
            # CATASTRO
            # =========================

            ws.cell(
                row=row,
                column=8,
                value=customer.provincia
            )

            ws.cell(
                row=row,
                column=9,
                value=customer.distrito
            )

            ws.cell(
                row=row,
                column=10,
                value=customer.sector
            )

            ws.cell(
                row=row,
                column=11,
                value=(
                    customer.manzana.codigo
                    if customer.manzana
                    else customer.mz or ""
                )
            )

            ws.cell(
                row=row,
                column=12,
                value=customer.predio
            )

            # =========================
            # LECTURA ANTERIOR
            # =========================

            ws.cell(
                row=row,
                column=13,
                value=(
                    float(assignment.previous_reading)
                    if assignment.previous_reading is not None
                    else ""
                )
            )

            ws.cell(
                row=row,
                column=14,
                value=(
                    assignment.previous_period.strftime('%Y-%m')
                    if assignment.previous_period
                    else ""
                )
            )

            # =========================
            # LECTURA ACTUAL
            # =========================

            current_cell = ws.cell(
                row=row,
                column=15,
                value=(
                    float(assignment.current_reading_value)
                    if getattr(
                        assignment,
                        'current_reading_value',
                        None
                    ) is not None
                    else ""
                )
            )

            # Ya registrado
            if assignment.has_current_reading:

                current_cell.fill = green_fill

            # Sin lectura anterior
            elif not assignment.previous_reading:

                current_cell.fill = yellow_fill

            row += 1

        # =========================
        # AUTO WIDTH
        # =========================

        for column_cells in ws.columns:

            length = max(
                len(str(cell.value or ""))
                for cell in column_cells
            )

            ws.column_dimensions[
                column_cells[0].column_letter
            ].width = length + 5

        # =========================
        # RESPONSE
        # =========================

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )

        response[
            'Content-Disposition'
        ] = (
            f'attachment; '
            f'filename="lecturas_{month}.xlsx"'
        )

        wb.save(response)

        return response

    @action(detail=False, methods=['get'])
    def export_history(self, request):

        year = request.query_params.get( 'year',datetime.now().year)

        if not year:
            return HttpResponse(
                'Debe enviar el parámetro year',
                status=400
            )

        year = int(year)

        assignments = (
            MeterAssignment.objects
            .select_related(
                'customer',
                'meter'
            )
            .filter(
                customer__state='active'
            )
            .order_by(
                'customer__sector',
                'customer__manzana__codigo',
                'customer__predio'
            )
        )

        wb = Workbook()

        ws = wb.active

        ws.title = f"HISTORIAL {year}"

        months = [
            "Enero",
            "Febrero",
            "Marzo",
            "Abril",
            "Mayo",
            "Junio",
            "Julio",
            "Agosto",
            "Septiembre",
            "Octubre",
            "Noviembre",
            "Diciembre",
        ]

        headers = [

            "Código",
            "Cliente",
            "Estado",
            "Observación",
            "Medidor",
            "Categoria",
            "Dirección",

            # Catastro
            "CR1",
            "CR2",
            "CR3",
            "CR4",
            "CR5",

        ] + months

        # =========================
        # HEADERS
        # =========================

        for col_num, header in enumerate(headers, 1):

            cell = ws.cell(row=1, column=col_num)

            cell.value = header

            cell.font = Font(bold=True)

        # =========================
        # DATA
        # =========================

        row = 2

        for assignment in assignments:

            customer = assignment.customer

            meter = assignment.meter

            # Código
            ws.cell(
                row=row,
                column=1,
                value=customer.codigo
            )

            # Cliente
            ws.cell(
                row=row,
                column=2,
                value=customer.full_name
            )

            # Estado
            ws.cell(
                row=row,
                column=3,
                value=customer.get_state_display()
            )

            # Observación
            ws.cell(
                row=row,
                column=4,
                value=customer.observation or ""
            )

            # Medidor
            ws.cell(
                row=row,
                column=5,
                value=meter.code if meter else ""
            )

            # Cate
            ws.cell(
                row=row,
                column=6,
                value = customer.get_category().name if customer else ""
            )


            # Dirección
            ws.cell(
                row=row,
                column=7,
                value=customer.address
            )

            # =========================
            # CATASTRO
            # =========================

            ws.cell(
                row=row,
                column=8,
                value=customer.provincia
            )

            ws.cell(
                row=row,
                column=9,
                value=customer.distrito
            )

            ws.cell(
                row=row,
                column=10,
                value=customer.sector
            )

            ws.cell(
                row=row,
                column=11,
                value=(
                    customer.manzana.codigo
                    if customer.manzana
                    else customer.mz or ""
                )
            )

            ws.cell(
                row=row,
                column=12,
                value=customer.predio
            )

            # =========================
            # LECTURAS DEL AÑO
            # =========================

            readings = customer.readings.filter(
                period__year=year
            )

            readings_map = {
                r.period.month: {
                    "reading": r.current_reading,
                    "observation": r.observation or ""
                }
                for r in readings
            }

            # Enero -> Diciembre
            for month_number in range(1, 13):

                data = readings_map.get(month_number)

                if data:

                    reading = data["reading"]
                    observation = data["observation"]

                    cell_value = f"{float(reading)}"

                    if observation:
                        cell_value += f" ({observation})"

                else:
                    cell_value = ""

                ws.cell(
                    row=row,
                    column=month_number + 11,
                    value=cell_value
                )

            row += 1

        # =========================
        # AUTO WIDTH
        # =========================

        for column_cells in ws.columns:

            length = max(
                len(str(cell.value or ""))
                for cell in column_cells
            )

            ws.column_dimensions[
                column_cells[0].column_letter
            ].width = length + 5

        # =========================
        # RESPONSE
        # =========================

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )

        response[
            'Content-Disposition'
        ] = (
            f'attachment; '
            f'filename="historial_lecturas_{year}.xlsx"'
        )

        wb.save(response)

        return response

class ReadingViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = Reading.objects.all().order_by('period')
    serializer_class = ReadingSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_class = ReadingFilter
    permission_classes = [IsNotReadOnly]

    def perform_update(self, serializer):
        instance = self.get_object()

        # 🔒 Bloqueo extra desde ViewSet
        if instance.paid:
            raise ValidationError(
                f"No se puede modificar la lectura de {instance.period.strftime('%Y-%m')} porque ya esta pagada."
            )

        return serializer.save()
    
    def perform_destroy(self, instance):

        # 🔒 No borrar si la deuda ya fue pagada
        if hasattr(instance, "debt") and instance.debt and instance.debt.paid:
            raise ValidationError({
                "error": "No se puede eliminar una lectura que ya está pagada."
            })

        # 🔒 No borrar si existen lecturas posteriores pagadas
        has_paid_next = Reading.objects.filter(
            customer=instance.customer,
            period__gt=instance.period,
            debt__paid=True
        ).exists()

        if has_paid_next:
            raise ValidationError({
                "error": "No se puede eliminar porque existen lecturas posteriores ya pagadas."
            })

        # Eliminar deuda asociada
        if hasattr(instance, "debt") and instance.debt:
            instance.debt.delete()

        # Eliminar lectura
        instance.delete()

    @action(detail=False, methods=['get'], url_path='has-history/(?P<customer_id>[^/.]+)')
    def has_history(self, request, customer_id=None):

        period = request.GET.get('period')
        reading_id = request.GET.get('reading_id')

        readings = Reading.objects.filter(
            customer_id=customer_id
        )

        # =====================================
        # ÚLTIMA LECTURA
        # =====================================
        last_reading = readings.order_by('-period').first()

        # =====================================
        # VALIDAR LECTURAS POSTERIORES
        # =====================================
        has_next_readings = False
        has_paid_next_readings = False

        if period:

            next_readings = readings.filter(
                period__gt=period
            )

            # excluir lectura actual en edición
            if reading_id:

                next_readings = next_readings.exclude(
                    id=reading_id
                )

            has_next_readings = next_readings.exists()

            has_paid_next_readings = next_readings.filter(
                paid=True
            ).exists()

        # =====================================
        # SIN HISTORIAL
        # =====================================
        if not last_reading:

            return Response({

                'hasHistory': False,

                'hasNextReadings': False,

                'hasPaidNextReadings': False,

                'lastReading': None

            })

        # =====================================
        # RESPUESTA
        # =====================================
        return Response({

            'hasHistory': True,

            'hasNextReadings': has_next_readings,

            'hasPaidNextReadings': has_paid_next_readings,

            'lastReading': {

                'id': last_reading.id,

                'period': last_reading.period,

                'previous_reading': last_reading.previous_reading,

                'current_reading': last_reading.current_reading,

                'consumption': last_reading.consumption,

                'paid': last_reading.paid,

            }

        })

    @action(detail=True, methods=['get'])
    def receipt(self, request, pk=None, **kwargs):

        tenant = request.tenant.schema_name
        company = Company.objects.first()

        last_reading = Reading.objects.filter(customer_id=pk).first()
        current_period = last_reading.period
        reading = Reading.objects.filter(
            customer_id=pk,
            period=current_period
        ).first()

        debt = Debt.objects.filter(
            customer_id=pk,
            period=current_period
        ).first()

        if not reading:

            return Response({"error": "No hay lecturas registradas"}, status=404)
        
        # conceptos que se deben mostrar en el recibo
        master_concepts = CashConcept.objects.filter(
            is_master_view=True,
            state=True
        ).order_by("id")

        # Obtener los importes originales solo si la deuda está pendiente
        detail_map = {}

        if debt and not debt.paid:
            detail_map = {
                detail.concept_id: detail.amount
                for detail in debt.details.all()
            }

        receipt_details = []

        for concept in master_concepts:
            receipt_details.append({
                "concept": concept,
                "amount": detail_map.get(concept.id, 0)
            })

        # Ruta al logo según el RUC
        logo_path = None

        if company and company.ruc:
           logo_path = request.build_absolute_uri(f"/media/{company.ruc}.jpeg")

        ###################################################### 
        #               DEUDAS ANTERIORES       
        ######################################################

        # obtener deudas anteriores no pagadas
        previous_debts = Debt.objects.filter(
            customer=reading.customer,
            paid=False,
            period__lt=reading.period,
            is_refinanced = False
        ).order_by("period")

        # Agrupar por año
        yearly_data = defaultdict(lambda: {"total": 0, "months": []})
        for d in previous_debts:
            year = d.period.year
            month = d.period.month
            yearly_data[year]["total"] += float(d.amount)
            yearly_data[year]["months"].append(month)

        grouped_debts = []
        for year, data in yearly_data.items():
            min_month = min(data["months"])
            max_month = max(data["months"])
            grouped_debts.append({
                "year": year,
                "total": f"{data['total']:.2f}",
                "from_month": format_date(date(year, min_month, 1), "MMMM", locale="es").capitalize(),
                "to_month": format_date(date(year, max_month, 1), "MMMM", locale="es").capitalize(),
            })

        grouped_debts.sort(key=lambda x: x["year"], reverse=True)
        total_previous_debt = previous_debts.aggregate(total=Sum("amount"))["total"] or 0


        ######################################################
        #           OTROS CONCEPTOS PENDIENTES
        ######################################################

        pending_services = ServiceCharge.objects.filter(
            customer=reading.customer,
            status='pending'
        ).exclude(
            invoice__status='cancelled'
        ).select_related("concept")

        total_other_services = pending_services.aggregate(
            total=Sum("amount")
        )["total"] or 0

        other_services = []

        for service in pending_services:

            other_services.append({
                "concept": service.concept.name,
                "description": service.description,
                "amount": service.amount,
                "created_at": service.created_at,
            })


        ######################################################
        #           CUOTA PENDIENTE REFINANCIAMIENTO
        ######################################################

        pending_installment = (
            RefinancingInstallment.objects
            .filter(
                refinancing__customer=reading.customer,
                paid=False,
                refinancing__paid=False
            )
            .select_related("refinancing")
            .order_by("due_date", "number")
            .first()
        )

        refinancing_data = None
        total_refinancing = 0

        if pending_installment:

            refinancing_data = {
                "number": pending_installment.number,
                "total_amount": pending_installment.total_amount,
                "due_date": pending_installment.due_date,
                "refinancing_id": pending_installment.refinancing.id,
            }

            total_refinancing = pending_installment.total_amount

        if debt and not debt.paid:
            total_month = debt.amount
        else:
            total_month = 0

        # Total de deudas anteriores, servicios y refinanciamiento
        total_previous_debt_global = (
            total_previous_debt
            + total_other_services
            + total_refinancing
        )

        # Importe total pendiente
        total_general = (
            total_month
            + total_previous_debt_global
        )

        # armamos la misma estructura que en el masivo
        readings_context = [{
            "debt": debt,
            "details": receipt_details,
            "reading": reading,
            "grouped_debts": grouped_debts,
            "total_previous_debt": total_previous_debt,
            "total_other_services": total_other_services,
            "total_previous_debt_global": total_previous_debt_global,
            "other_services": other_services,
            "refinancing_data": refinancing_data,
            "total_month": total_month,
            "total_general": total_general,
        }]

        print({
            "debt": debt,
            "details": receipt_details,
            "reading": reading,
            "grouped_debts": grouped_debts,
            "total_previous_debt": total_previous_debt,
            "total_other_services": total_other_services,
            "total_previous_debt_global" : total_previous_debt_global,
            "other_services": other_services,
            "refinancing_data": refinancing_data,
            "total_general": total_general,
        })


        if tenant == 'chilca':

            background_image = request.build_absolute_uri(f"/media/chilca.jpeg")

            html = render_to_string("agua/chilca_individual.html", {
                "readings_context": readings_context,
                "company": company,
                "company_logo": logo_path,
                "background_image" : background_image
            })

        else:

            html = render_to_string("agua/recibo.html", {
                "readings_context": readings_context,
                "company": company,
                "company_logo": logo_path,
            })

        pdf_bytes = HTML(string=html, base_url=request.build_absolute_uri('/')).write_pdf()

        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename=recibo_{reading.customer.codigo}_{reading.period.strftime("%Y-%m")}.pdf"'
        return response

    @action(detail=False, methods=['get'])
    def get_progress(self, request):

        period = request.query_params.get("month")

        if not period:
            return Response(
                {"error": "month requerido"},
                status=400
            )

        year, month = map(int, period.split('-'))
        period_date = date(year, month, 1)

        # ============================================================
        # CLIENTES QUE REALMENTE DEBEN SER LEÍDOS
        # MISMA FUENTE QUE get_catastral_queryset()
        # ============================================================

        assignments = MeterAssignment.objects.filter(
            customer__state='active',
            is_active=True,
        )

        total = assignments.count()

        # ============================================================
        # ASIGNACIONES QUE TIENEN LECTURA EN EL PERÍODO
        # ============================================================

        readings = Reading.objects.filter(
            customer=OuterRef('customer'),
            meter=OuterRef('meter'),
            period=period_date,
        )

        assignments = assignments.annotate(
            has_reading=Exists(readings)
        )

        registrados = assignments.filter(
            has_reading=True
        ).count()

        # ============================================================
        # PORCENTAJE
        # ============================================================

        porcentaje = (
            (registrados / total) * 100
            if total
            else 0
        )

        return Response({
            "total": total,
            "registrados": registrados,
            "pendientes": total - registrados,
            "porcentaje": round(porcentaje, 2),
        })

class ReadingGenerationViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = ReadingGeneration.objects.all()
    serializer_class = ReadingGenerationSerializer

    @transaction.atomic
    def create(self, request, *args, **kwargs):

        period_str = request.data.get("period")

        if not period_str:
            
            return Response({"error": "Falta el periodo (YYYY-MM)"}, status=400)

        try:

            period_date = datetime.strptime(period_str + "-01", "%Y-%m-%d").date()

        except ValueError:

            return Response({"error": "Formato inválido de periodo"}, status=400)

        # Validar si ya existe una generación para ese periodo
        if ReadingGeneration.objects.filter(period=period_date).exists():

           return Response({"error": f"Ya se generaron lecturas para {period_str}."}, status=400)

        customers = Customer.objects.filter(state__in=['active', 'inactive'], status=True)

        created = 0
        skipped_existing = 0
        skipped_paid = 0
        skipped_meter = 0

        for customer in customers:

            # Obtener la categoría efectiva
            tariff, from_zone = customer.get_category_info()

            # Si tiene medidor y la categoría NO proviene de la zona,
            # no se genera lectura fija.
            if customer.has_meter and not from_zone:
                skipped_meter += 1
                continue

            # Verificar si ya tiene una lectura para ese periodo
            if Reading.objects.filter(customer=customer, period=period_date).exists():

                skipped_existing += 1
                continue

            # Verificar si ya tiene una deuda pagada de ese periodo
            if Debt.objects.filter(customer=customer, period=period_date, paid=True).exists():

                skipped_paid += 1
                continue
          
            sub_total_amount = tariff.price_water + tariff.price_sewer

            # Crear lectura
            Reading.objects.create(

                customer=customer,
                period=period_date,
                previous_reading=0,
                current_reading=0,
                consumption=0,

                total_water=tariff.price_water,
                total_sewer=tariff.price_sewer,
     
                sub_total_amount=sub_total_amount,
                total_amount=sub_total_amount,

                paid=False,

                date_of_issue=request.data.get("date_of_issue"),
                date_of_due=request.data.get("date_of_due"),
                date_of_cute=request.data.get("date_of_cute")

            )

            created += 1

        # Registrar la generación
        ReadingGeneration.objects.create(
            period=period_date,
            created_by=None,
            total_generated=created,
            notes=request.data.get("notes") or "Generación automática para clientes",
            date_of_issue=request.data.get("date_of_issue"),
            date_of_due=request.data.get("date_of_due"),
            date_of_cute=request.data.get("date_of_cute")
        )

        return Response({

            "message": f"Generación completada para {period_str}.",
            "total_creados": created,
            "omitidos_existentes": skipped_existing,
            "omitidos_pagados": skipped_paid,
            "omitidos_con_medidor": skipped_meter,

        }, status=201)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def recreate_missing(self, request, pk=None, **kwargs):

        return
        reading_generation = self.get_object()
        period_date = reading_generation.period

        # Zonas donde la categoría aplica a toda la zona
        zone_ids = CategoryZone.objects.filter(
            apply_all=True
        ).values_list(
            "zone_id",
            flat=True
        )

        # Manzanas donde la categoría aplica parcialmente
        block_ids = CategoryZoneBlock.objects.filter(
            category_zone__apply_all=False
        ).values_list(
            "block_id",
            flat=True
        )

        customers = (
            Customer.objects
            .filter(
                status=True,
                state__in=["active", "inactive"]
            )
            .filter(
                Q(zona_id__in=zone_ids) |
                Q(manzana_id__in=block_ids)
            )
            .select_related(
                "zona",
                "manzana"
            )
            .distinct()
        )

        recreated = 0
        skipped_paid = []

        for customer in customers:

            tariff, _ = customer.get_category_info()

            # Buscar deuda del periodo
            debt = Debt.objects.filter(
                customer=customer,
                period=period_date
            ).first()

            # Si la deuda ya fue pagada, no tocar
            if debt and debt.paid:

                skipped_paid.append({
                    "id": customer.id,
                    "codigo": customer.codigo,
                    "cliente": customer.full_name,
                    "zona": customer.zona.name if customer.zona else None,
                    "motivo": "La deuda ya fue pagada."
                })

                continue

            # Eliminar deuda pendiente
            if debt:
                debt.delete()

            # Eliminar lectura del periodo
            Reading.objects.filter(
                customer=customer,
                period=period_date
            ).delete()

            # Recrear lectura
            Reading.objects.create(
                customer=customer,
                period=period_date,
                previous_reading=0,
                current_reading=0,
                consumption=0,
                paid=False,
                date_of_issue=reading_generation.date_of_issue,
                date_of_due=reading_generation.date_of_due,
                date_of_cute=reading_generation.date_of_cute,
            )

            recreated += 1

        return Response({

            "message": f"Recreación completada para {period_date}.",
            "total_recreados": recreated,

            "omitidos_pagados": {
                "total": len(skipped_paid),
                "customers": skipped_paid,
            }

        }, status=200)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):

        instance = self.get_object()
        period = instance.period

        # Filtrar lecturas eliminables
        readings_to_delete = Reading.objects.filter(
            period=period,
        )

        deleted_count = readings_to_delete.count()

        # Eliminar deudas vinculadas a esas lecturas
        debts_to_delete = Debt.objects.filter(
            period=period,
            reading__in=readings_to_delete
        )
        debts_to_delete.delete()

        # Eliminar lecturas
        readings_to_delete.delete()

        # Eliminar la generación
        instance.delete()

        return Response({"message": f"Generación del periodo {period.strftime('%Y-%m')} anulada correctamente.", "lecturas_eliminadas": deleted_count}, status=204)

    # RECIBOS POR CALLE
    @action(detail=False, methods=['get'])
    def download_all_receipts(self, request):
        """
        Descargar un único PDF con todos los recibos de este periodo
        dentro de un ZIP
        """
        company = Company.objects.first()

        month = request.query_params.get("month")
        calle_id = request.query_params.get("calle")
        tenant = request.tenant.schema_name

            # Ruta al logo según el RUC
        logo_path = None

        if company and company.ruc:

            abs_logo_path = os.path.join(settings.MEDIA_ROOT, f"{company.ruc}.jpeg")

            if os.path.exists(abs_logo_path):

               logo_path = Path(abs_logo_path).as_uri()


        if not month:
            return Response({"error": "Debe enviar el parámetro month"}, status=400)

        # 🔹 convertir "2026-04" → date
        try:
            period = datetime.strptime(month, "%Y-%m").date()
        except ValueError:
            return Response({"error": "Formato de month inválido (YYYY-MM)"}, status=400)

        # 🔹 base queryset
        readings = Reading.objects.filter(
            period__year=period.year,
            period__month=period.month
        ).select_related("customer", "customer__calle")

        # conceptos que se deben mostrar en el recibo
        master_concepts = CashConcept.objects.filter(is_master_view=True,state=True).order_by("id")

        # 🔹 filtro por calle (opcional)
        calle = None
        if calle_id:
            calle = Calle.objects.get(pk=calle_id)
            readings = readings.filter(customer__calle_id=calle_id)


        if not readings.exists():
            return Response(
                {"error": "No hay lecturas con calle asignada para este periodo"},
                status=400
            )

        all_readings_context = []

        for reading in readings:
             
            receipt_details = []

            debt = Debt.objects.filter( customer_id=reading.customer_id, period=reading.period).first()

            if not debt:
               
               continue
        
            # convertir detalles de deuda a diccionario
            detail_map = {
                detail.concept_id: detail.amount
                for detail in debt.details.all()
            }

            for concept in master_concepts:

                receipt_details.append({
                    "concept": concept,
                    "amount": detail_map.get(concept.id, 0)
                })
                    # obtener deudas anteriores no pagadas
            previous_debts = Debt.objects.filter(
                customer=reading.customer,
                paid=False,
                period__lt=reading.period
            ).order_by("period")

            # Agrupar por año
            yearly_data = defaultdict(lambda: {"total": 0, "months": []})
            for d in previous_debts:
                year = d.period.year
                month = d.period.month
                yearly_data[year]["total"] += float(d.amount)
                yearly_data[year]["months"].append(month)

            grouped_debts = []
            for year, data in yearly_data.items():
                min_month = min(data["months"])
                max_month = max(data["months"])
                grouped_debts.append({
                    "year": year,
                    "total": f"{data['total']:.2f}",
                    "from_month": format_date(date(year, min_month, 1), "MMMM", locale="es").capitalize(),
                    "to_month": format_date(date(year, max_month, 1), "MMMM", locale="es").capitalize(),
                })

            grouped_debts.sort(key=lambda x: x["year"], reverse=True)

            total_previous_debt = previous_debts.aggregate(total=Sum("amount"))["total"] or 0

            ######################################################
            #           OTROS CONCEPTOS PENDIENTES
            ######################################################

            pending_services = ServiceCharge.objects.filter(
                customer=reading.customer,
                status='pending'
            ).exclude(
                invoice__status='cancelled'
            ).select_related("concept")

            total_other_services = pending_services.aggregate(
                total=Sum("amount")
            )["total"] or 0

            other_services = []

            for service in pending_services:

                other_services.append({
                    "concept": service.concept.name,
                    "description": service.description,
                    "amount": service.amount,
                    "created_at": service.created_at,
                })

            ######################################################
            #           CUOTA PENDIENTE REFINANCIAMIENTO
            ######################################################

            pending_installment = (
                RefinancingInstallment.objects
                .filter(
                    refinancing__customer=reading.customer,
                    paid=False,
                    refinancing__paid=False
                )
                .select_related("refinancing")
                .order_by("due_date", "number")
                .first()
            )

            refinancing_data = None
            total_refinancing = 0

            if pending_installment:

                refinancing_data = {
                    "number": pending_installment.number,
                    "total_amount": pending_installment.total_amount,
                    "due_date": pending_installment.due_date,
                    "refinancing_id": pending_installment.refinancing.id,
                }

                total_refinancing = pending_installment.total_amount

            if debt.paid:

                total_general = (total_previous_debt + total_other_services + total_refinancing)

            else:

                total_general = ( debt.amount + total_previous_debt + total_other_services + total_refinancing)

            total_previous_debt_global = (total_previous_debt +  total_other_services + total_refinancing)

            all_readings_context.append({
                "debt": debt,
                "details": receipt_details,
                "reading": reading,
                "grouped_debts": grouped_debts,
                "total_previous_debt": total_previous_debt,
                "total_other_services": total_other_services,
                "total_previous_debt_global" : total_previous_debt_global,
                "other_services": other_services,
                "refinancing_data": refinancing_data,
                "total_general": total_general,
            })
        
        background_image = None
        template = "agua/recibo.html"

        if tenant == 'chilca':

            background_image = request.build_absolute_uri(f"/media/chilca.png")
            template = "agua/chilca.html"

        # Renderizamos todos los recibos (un reading por página)
        html_content = render_to_string(template, {
            "readings_context": all_readings_context,
            "company": company,
            "company_logo": logo_path,
            "background_image" : background_image
        })

        pdf_bytes = HTML(string=html_content, base_url=request.build_absolute_uri('/')).write_pdf()
        filename = f"recibos_{month}"
        if calle:
           filename = f"{calle.name}_{month}"
        # Devolvemos directamente el PDF
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = (
            f'attachment; filename="{filename}.pdf"'
        )

        return response
 
    # POR ZONA / TICKET
    @action(detail=True, methods=['post'])
    def generate_receipts(self, request, pk=None):

        reading_generation = self.get_object()

        type_ = request.data.get("type", "masivo")
        month = request.data.get("month")
        date_of_issue = request.data.get("date_of_issue")
        date_of_due = request.data.get("date_of_due")
        date_of_cute = request.data.get("date_of_cute")

        updated_count = Reading.objects.filter(
        
            period=reading_generation.period
        
        ).update(
        
            date_of_issue=date_of_issue,
            date_of_due=date_of_due,
            date_of_cute=date_of_cute
        )

        schema_name = request.tenant.schema_name

        if not month:

            raise ValidationError("El campo 'month' es obligatorio")

        try:
            period = datetime.strptime(month, "%Y-%m").date()
        except ValueError:
            raise ValidationError("Formato inválido. Use YYYY-MM")

        description = f"Generación masiva de recibos - Periodo: {period.strftime('%Y-%m')}"
      
        zona_value = None

        if type_ == 'zona':
            zona_pk = request.data.get("zona")

            if not zona_pk:
                raise ValidationError("Debe enviar zona")

            zona = Zona.objects.filter(pk=zona_pk).first()
            if not zona:
                raise ValidationError("Zona no encontrada")

            description = f"Generación de recibos - Zona: {zona.name} - Periodo: {period.strftime('%Y-%m')}"
            zona_value = zona.pk

        elif type_ != "masivo":
            
            raise ValidationError("Tipo inválido")

        # 🔥 IMPORTANTE: transacción para evitar duplicados de ticket
        with transaction.atomic():

            ticket = generate_ticket(period)

            batch = ReceiptBatch.objects.create(
                tenant=request.tenant.schema_name,
                period=period,
                type=type_,
                status="pending",
                description=description,
                ticket=ticket,
                zona_id=zona_value
            )

        async_task(
            "apps.agua.tasks.receipt_tasks.generate_receipts_task",
            batch.id,
            schema_name
        )

        return Response({
            "message": (
                f"Se ha generado un ticket para la generación de recibos. "
                f"El número de ticket es {batch.ticket}. "
                f"Puede verificar el estado en el módulo de Recibos."
            ),
            "ticket": batch.ticket,
            "status": "started"
        })
    
    @action(detail=False, methods=['get'])
    def download_receipts(self, request):

        batch_id = request.query_params.get("batch_id")
        batch = ReceiptBatch.objects.get(id=batch_id)
        schema_name = request.tenant.schema_name

        base_path = os.path.join(
            settings.MEDIA_ROOT,
            "tenants",
            schema_name,
            "recibos",
            batch.ticket,
            str(batch.period)
        )

        zip_path = os.path.join(base_path, f"{batch.ticket}.zip")

        # 🔥 crear zip solo si no existe
        if not os.path.exists(zip_path):

            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:

                for root, dirs, files in os.walk(base_path):
                    for file in files:
                        if file.endswith(".pdf"):
                            full_path = os.path.join(root, file)
                            arcname = os.path.relpath(full_path, base_path)
                            zipf.write(full_path, arcname)

        return FileResponse(open(zip_path, 'rb'), as_attachment=True)

    @action(detail=False, methods=['get'])
    def by_period(self, request):

        period = request.query_params.get("period")

        if not period:
            return Response({"error": "period requerido (YYYY-MM)"}, status=400)

        try:
            year, month = map(int, period.split('-'))
            period_date = date(year, month, 1)
        except:
            return Response({"error": "Formato inválido"}, status=400)

        generation = ReadingGeneration.objects.filter(period=period_date).first()

        if not generation:
            return Response({
                "exists": False
            })

        return Response({
            "exists": True,
            "id": generation.id,
            "period": generation.period,
            "status": "open",  # luego puedes hacerlo dinámico
            "total_generated": generation.total_generated
        })

class DebtViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = Debt.objects.all().order_by('period')
    serializer_class = DebtSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_class = DebtFilter

    permission_classes = [IsNotReadOnly]

    @transaction.atomic
    def create(self, request, *args, **kwargs):

        tenant = request.tenant.schema_name
        data = request.data

        customer_id = data.get("customer")
        period_str = data.get("period")

        # Validaciones básicas
        if not customer_id or not period_str:
            raise ValidationError(
                "Debe enviar 'customer' y 'period'."
            )

        # Normalizar periodo al primer día del mes
        try:

            period = date.fromisoformat(period_str)

        except ValueError:

            raise ValidationError(
                "El formato del periodo es inválido."
            )

        normalized_period = date(
            period.year,
            period.month,
            1
        )

        # Obtener cliente
        try:

            customer = Customer.objects.select_related(
                "category"
            ).get(id=customer_id)

        except Customer.DoesNotExist:

            raise ValidationError(
                "El cliente no existe."
            )

        # Evitar duplicados
        if Debt.objects.filter(customer=customer,period=normalized_period).exists():

           raise ValidationError("Ya existe una deuda para este cliente y periodo.")

        # =========================
        # MONTOS BASE
        # =========================

        category = customer.get_category()

        total_water = category.price_water or Decimal("0.00")
        total_sewer = category.price_sewer or Decimal("0.00")

        billing_type = customer.billing_type or "both"

        if customer.special_amount:

           total_water = customer.special_amount
           total_sewer = customer.special_amount

        # Ajustar según tipo de facturación

        if billing_type == "water":

            total_sewer = Decimal("0.00")

        elif billing_type == "sewer":

            total_water = Decimal("0.00")

        # =========================
        # CONCEPTOS ADICIONALES
        # =========================

        price_clean = get_concept_total("price_clean")
        price_fixed_charge = get_concept_total("price_fixed_charge")
        price_maintenance = get_concept_total( "price_maintenance")

        # =========================
        # LÓGICA PERSONALIZADA TENANT
        # =========================

        if tenant == "pangoa":

            if customer.state == "inactive":

                total_water = Decimal("0.00")
                total_sewer = Decimal("0.00")

            else:

                price_fixed_charge = 0
                price_maintenance = 0

        # =========================
        # TOTALES
        # =========================

        total_amount_reading = (total_water + total_sewer)

        total_amount_debt = (
            total_amount_reading +
            price_clean +
            price_fixed_charge +
            price_maintenance
        )

        # =========================
        # CREAR LECTURA
        # =========================

        reading = None

        # Crear lectura SOLO si tiene no medidor
        if not customer.has_meter:

            reading = Reading(
                customer=customer,
                period=normalized_period,
                current_reading=Decimal("0.000"),
                has_meter=customer.has_meter,
                total_water=total_water,
                total_sewer=total_sewer,
                sub_total_amount=total_amount_reading,
                total_amount=total_amount_reading,
            )

            reading.save(skip_process=True)

        # =========================
        # CREAR DEUDA
        # =========================

        debt = Debt.objects.create(
            customer=customer,
            period=normalized_period,
            amount=total_amount_debt,
            description=(
                f"Deuda del periodo "
                f"{period.strftime('%Y-%m')}"
            ),
            reading=reading,
        )

        registrar_auditoria(
            user_id=request.user.id,
            action="create",
            instance=debt,
            new_data={
                "customer_id": debt.customer_id,
                "period": str(debt.period),
                "description": debt.description,
                "amount": str(debt.amount),
                "paid": debt.paid,
                "is_refinanced": debt.is_refinanced,
                "reading_id": debt.reading_id,
            },
            description="Creación de deuda",
            ip_address=request.META.get("REMOTE_ADDR"),
            user_agent=request.META.get("HTTP_USER_AGENT"),
        )


        # =========================
        # DETALLE DE CONCEPTOS
        # =========================

        concept_map = {

            "price_water": total_water,
            "price_sewer": total_sewer,

            "price_clean": price_clean,
            "price_fixed_charge": price_fixed_charge,
            "price_maintenance": price_maintenance,
        }

        concepts = {
            concept.system_key: concept
            for concept in CashConcept.objects.filter(
                system_key__in=concept_map.keys()
            )
        }

        for system_key, amount in concept_map.items():

            if amount > 0:

                DebtDetail.objects.create(
                    debt=debt,
                    concept=concepts[system_key],
                    amount=amount
                )

        # =========================
        # RESPUESTA
        # =========================

        serializer = self.get_serializer(debt)

        return Response(
            serializer.data,
            status=status.HTTP_201_CREATED
        )
    
    @transaction.atomic
    def update(self, request, *args, **kwargs):

        instance = self.get_object()
        data = request.data

        # ==========================================
        # ESTADO ANTERIOR
        # ==========================================

        old_data = {
            "customer_id": instance.customer_id,
            "period": str(instance.period),
            "description": instance.description,
            "amount": str(instance.amount),
            "paid": instance.paid,
            "is_refinanced": instance.is_refinanced,
            "reading_id": instance.reading_id,
            "details": [
                {
                    "id": detail.id,
                    "concept_id": detail.concept_id,
                    "amount": str(detail.amount),
                }
                for detail in instance.details.all()
            ],
        }

        details_data = data.get("details", [])

        sent_ids = [d.get("id") for d in details_data if d.get("id")]

        # eliminar los detalles que ya no vienen
        for detail in instance.details.all():

            if detail.id not in sent_ids:
                detail.delete()

        for d in details_data:

            detail_id = d.get("id")
            concept_id = d.get("concept_id")
            amount = d.get("amount")
            
            detail = DebtDetail.objects.get(id=detail_id, debt=instance)
            detail.concept_id = concept_id or detail.concept_id
            detail.amount = amount
            detail.save()

        # recalcular total
        total = sum(detail.amount for detail in instance.details.all())
      
        instance.amount = total
        instance.save()

        new_data = {
            "customer_id": instance.customer_id,
            "period": str(instance.period),
            "description": instance.description,
            "amount": str(instance.amount),
            "paid": instance.paid,
            "is_refinanced": instance.is_refinanced,
            "reading_id": instance.reading_id,
            "details": [
                {
                    "id": detail.id,
                    "concept_id": detail.concept_id,
                    "amount": str(detail.amount),
                }
                for detail in instance.details.all()
            ],
        }

        registrar_auditoria(
            user_id=request.user.id,
            action="update",
            instance=instance,
            old_data=old_data,
            new_data=new_data,
            description="Modificación de deuda",
            ip_address=request.META.get("REMOTE_ADDR"),
            user_agent=request.META.get("HTTP_USER_AGENT"),
        )

        serializer = self.get_serializer(instance)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):

        instance = self.get_object()

        old_data = {
            "customer_id": instance.customer_id,
            "period": str(instance.period),
            "description": instance.description,
            "amount": str(instance.amount),
            "paid": instance.paid,
            "is_refinanced": instance.is_refinanced,
            "reading_id": instance.reading_id,
            "details": [
                {
                    "id": detail.id,
                    "concept_id": detail.concept_id,
                    "amount": str(detail.amount),
                }
                for detail in instance.details.all()
            ],
        }

        registrar_auditoria(
            user_id=request.user.id,
            action="delete",
            instance=instance,
            old_data=old_data,
            description="Eliminación de deuda",
            ip_address=request.META.get("REMOTE_ADDR"),
            user_agent=request.META.get("HTTP_USER_AGENT"),
        )

        instance.delete()

        return Response(
            status=status.HTTP_204_NO_CONTENT
        )

    @action(detail=True, methods=["post"])
    def create_reading(self, request, pk=None):
        debt = self.get_object()

        if debt.reading:

            return Response(
                {"detail": "Esta deuda ya tiene una lectura vinculada."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Crear lectura SIN procesar
        reading = Reading(
            customer=debt.customer,
            paid=debt.paid,
            period=debt.period,
            current_reading=Decimal("0.000"),
            has_meter=debt.customer.has_meter,
        )

        reading.save(skip_process=True)  # 👈 aquí usamos el flag

        # Vincular lectura con deuda existente
        debt.reading = reading
        debt.save(update_fields=["reading"])

        return Response(
            {"detail": f"Lectura creada y vinculada correctamente a la deuda {debt.id}."},
            status=status.HTTP_201_CREATED
        )

    @action(detail=False, methods=['post'])
    def refinanciar(self, request):

        tenant = request.tenant.schema_name

        customer_id = request.data.get("customer_id")
        items = request.data.get("items", [])

        try:
            initial_payment = Decimal(
                request.data.get("initial_payment") or "0"
            )
        except (InvalidOperation, TypeError):
            raise ValidationError({
                "error": "Monto de adelanto inválido."
            })

        cuotas = int(request.data.get("cuotas", 1))

        if cuotas <= 0:

            raise ValidationError({"error" :'Cuotas invalidas'})

        total = Decimal('0')

        ####################################################
        # DEUDAS
        ####################################################

        ####################################################
        # DEUDAS DE CONSUMO
        ####################################################

        years = [
            item["year"]
            for item in items
            if item["type"] == "consumption"
        ]

        debts = Debt.objects.none()

        if years:

            debts = Debt.objects.filter(
                customer_id=customer_id,
                paid=False,
                is_refinanced=False,
                period__year__in=years
            )

            total += (
                debts.aggregate(total=Sum("amount"))["total"]
                or Decimal("0")
            )


        ####################################################
        # SERVICE CHARGES
        ####################################################

        service_ids = [
            item["id"]
            for item in items
            if item["type"] == "service"
        ]

        service_charges = ServiceCharge.objects.none()

        if service_ids:

            service_charges = ServiceCharge.objects.filter(
                customer_id=customer_id,
                id__in=service_ids,
                status="pending",
                is_refinanced=False
            )

            total += (
                service_charges.aggregate(total=Sum("amount"))["total"]
                or Decimal("0")
            )

        if initial_payment < 0:
          
            raise ValidationError({"error" :'El adelanto no puede ser negativo.'})

        if initial_payment >= total:
 
           raise ValidationError({"error" :'El adelanto debe ser menor al total de la deuda.'})

        ####################################################
        # CUOTA INICIAL
        ####################################################


        original_amount = total

        total = (
            total - initial_payment
        ).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP
        )

        has_debts = debts.exists()
        has_services = service_charges.exists()

        if has_debts and has_services:
            refinancing_type = "mixed"
        elif has_debts:
            refinancing_type = "debt"
        elif has_services:
            refinancing_type = "service"
        else:
            raise ValidationError({"error" :'No existen elementos para refinanciar.'})
        ####################################################
        # INTERES
        ####################################################

        INTEREST_RATE = Decimal('0')

        if tenant == 'chilca':

            INTEREST_RATE = Decimal('0.002')

        total_interest_rate = (
            INTEREST_RATE * cuotas
        )

        interest_amount = (
            total * total_interest_rate
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

        total_with_interest = (
            total + interest_amount
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

        ####################################################
        # CUOTAS BASE
        ####################################################

        capital_per_installment = (
            total / cuotas
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

        interest_per_installment = (
            interest_amount / cuotas
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

        total_installment = (
            capital_per_installment +
            interest_per_installment
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

        with transaction.atomic():

            ####################################################
            # REFINANCIACION
            ####################################################

            ref = DebtRefinancing.objects.create(

                customer_id=customer_id,

                total_amount=total,

                interest_rate=INTEREST_RATE,

                interest_amount=interest_amount,

                total_amount_with_interest=total_with_interest,

                installments=cuotas,

                type = refinancing_type,

                original_amount = original_amount,

                initial_payment = initial_payment

            )

            if initial_payment > 0:

                RefinancingInstallment.objects.create(

                    refinancing=ref,

                    number=0,

                    capital_amount=initial_payment,

                    interest_amount=Decimal("0.00"),

                    total_amount=initial_payment,

                    due_date=now().date()

                )


            ####################################################
            # VINCULAR DEUDAS
            ####################################################

            for d in debts:

                DebtRefinancingDetail.objects.create(
                    refinancing=ref,
                    debt=d
                )

                d.is_refinanced = True

                d.save()

            ####################################################
            # VINCULAR SERVICE CHARGES
            ####################################################

            for s in service_charges:

                ServiceRefinancingDetail.objects.create(
                    refinancing=ref,
                    service_charge=s,
                )

                s.is_refinanced = True
                s.status = 'refinanced'
                s.save()

            ####################################################
            # GENERAR CRONOGRAMA
            ####################################################

            generated_total = Decimal('0')

            for i in range(1, cuotas + 1):

                due_date = (
                    now().date() +
                    relativedelta(months=i)
                )

                ############################################
                # AJUSTAR ULTIMA CUOTA
                ############################################

                if i == cuotas:

                    cuota_total = (
                        total_with_interest -
                        generated_total
                    ).quantize(
                        Decimal('0.01'),
                        rounding=ROUND_HALF_UP
                    )

                else:

                    cuota_total = total_installment

                    generated_total += cuota_total

                ############################################
                # CAPITAL AJUSTADO
                ############################################

                capital = (
                    cuota_total -
                    interest_per_installment
                ).quantize(
                    Decimal('0.01'),
                    rounding=ROUND_HALF_UP
                )

                RefinancingInstallment.objects.create(

                    refinancing=ref,

                    number=i,

                    capital_amount=capital,

                    interest_amount=interest_per_installment,

                    total_amount=cuota_total,

                    due_date=due_date

                )

        return Response({

            "message": "Refinanciacion creada correctamente",

            "subtotal": total,

            "interest_amount": interest_amount,

            "total": total_with_interest,

            "cuotas": cuotas

        })

    @action(detail=False, methods=['post'])
    def preview_refinanciamiento(self, request):

        tenant = request.tenant.schema_name
    
        customer_id = request.data.get("customer_id")
        items = request.data.get("items", [])

        try:
            initial_payment = Decimal(
                request.data.get("initial_payment") or "0"
            )
        except (InvalidOperation, TypeError):
            raise ValidationError({
                "error": "Monto de adelanto inválido."
            })
        
        cuotas = int(request.data.get("cuotas", 1))

        if cuotas <= 0:

            raise ValidationError({"error" :'Cuotas invalidas'})

        total = Decimal('0')

        ####################################################
        # DEUDAS
        ####################################################

        ####################################################
        # DEUDAS DE CONSUMO
        ####################################################

        years = [
            item["year"]
            for item in items
            if item["type"] == "consumption"
        ]

        debts = Debt.objects.none()

        if years:

            debts = Debt.objects.filter(
                customer_id=customer_id,
                paid=False,
                is_refinanced=False,
                period__year__in=years
            )

            total += (
                debts.aggregate(total=Sum("amount"))["total"]
                or Decimal("0")
            )


        ####################################################
        # SERVICE CHARGES
        ####################################################

        service_ids = [
            item["id"]
            for item in items
            if item["type"] == "service"
        ]

        service_charges = ServiceCharge.objects.none()

        if service_ids:

            service_charges = ServiceCharge.objects.filter(
                customer_id=customer_id,
                id__in=service_ids,
                status="pending",
                is_refinanced=False
            )

            total += (
                service_charges.aggregate(total=Sum("amount"))["total"]
                or Decimal("0")
            )

        if initial_payment < 0:
          
            raise ValidationError({"error" :'El adelanto no puede ser negativo.'})

        if initial_payment >= total:
 
           raise ValidationError({"error" :'El adelanto debe ser menor al total de la deuda.'})

        original_amount = total

        total = (
            total - initial_payment
        ).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP
        )

        ####################################################
        # INTERES
        ####################################################

        INTEREST_RATE = Decimal('0')

        if tenant == 'chilca':

            INTEREST_RATE = Decimal('0.002')


        total_interest_rate = (
            INTEREST_RATE * cuotas
        )

        interest_amount = (
            total * total_interest_rate
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

        total_with_interest = (
            total + interest_amount
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

        ####################################################
        # CUOTAS BASE
        ####################################################

        capital_per_installment = (
            total / cuotas
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

        interest_per_installment = (
            interest_amount / cuotas
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

        total_installment = (
            capital_per_installment +
            interest_per_installment
        ).quantize(
            Decimal('0.01'),
            rounding=ROUND_HALF_UP
        )

        cuotas_preview = []

        generated_total = Decimal('0')

        ####################################################
        # CRONOGRAMA
        ####################################################

        for i in range(1, cuotas + 1):

            due_date = (
                now().date() +
                relativedelta(months=i)
            )

            ############################################
            # AJUSTAR ULTIMA CUOTA
            ############################################

            if i == cuotas:

                cuota_total = (
                    total_with_interest -
                    generated_total
                ).quantize(
                    Decimal('0.01'),
                    rounding=ROUND_HALF_UP
                )

            else:

                cuota_total = total_installment

                generated_total += cuota_total

            ############################################
            # CAPITAL AJUSTADO
            ############################################

            capital = (
                cuota_total -
                interest_per_installment
            ).quantize(
                Decimal('0.01'),
                rounding=ROUND_HALF_UP
            )

            cuotas_preview.append({

                "numero": i,

                "fecha_vencimiento": due_date,

                "capital": capital,

                "interes": interest_per_installment,

                "total": cuota_total

            })

        return Response({

            "original_amount": original_amount,

            "initial_payment": initial_payment,

            "subtotal": total,

            "interest_rate": INTEREST_RATE,

            "interest_amount": interest_amount,

            "total": total_with_interest,

            "cuotas": cuotas_preview

        })

    @action(detail=True, methods=["post"])
    def toggle_paid(self, request, pk=None):

        debt = self.get_object()

        # Si actualmente está pagada, se intentará anular el pago.
        if debt.paid:
            invoice_link = debt.invoice_links.filter(
                invoice__status="active"
            ).select_related("invoice").first()

            if invoice_link:
                return Response(
                    {
                        "error": (
                            "No se puede modificar el estado de pago porque "
                            f"la deuda pertenece a la factura "
                            f"{invoice_link.invoice.code}. "
                            "Primero debe anular la factura."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            debt.motive = None
            debt.paid = False
            debt.paid_by = None

            debt.save(update_fields=["paid", "paid_by"])

        else:
            # Para marcar la deuda como pagada, el motivo es obligatorio.
            motive = request.data.get("motive", "").strip()

            if not motive:
                return Response(
                    {
                        "error": "Debe indicar el motivo por el cual se realiza el pago."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            debt.paid = True
            debt.motive = motive

            # Guardar el usuario solo si está autenticado.
            debt.paid_by = (
                request.user
                if request.user and request.user.is_authenticated
                else None
            )

            debt.save(update_fields=["paid", "motive", "paid_by"])

        # Sin recalcular importes ni otros valores.
        if debt.reading:
            debt.reading.paid = debt.paid
            debt.reading.save(
                skip_process=True,
                update_fields=["paid"],
            )

        return Response({
            "success": True,
            "paid": debt.paid,
            "motive": debt.motive,
            "paid_by": debt.paid_by_id,
        })

    @action(detail=False, methods=["GET"])
    def summary(self, request):

        customer_id = request.query_params.get("customer")

        if not customer_id:
            return Response(
                {"error": "Debe enviar el parámetro customer"},
                status=400
            )

        ####################################################
        # DEUDAS DE CONSUMO
        ####################################################

        debts = (
            Debt.objects
            .filter(
                customer_id=customer_id,
                paid=False,
                is_refinanced=False
            )
            .prefetch_related("details__concept")
            .order_by("period")
        )

        yearly = defaultdict(
            lambda: {
                "total": Decimal("0"),
                "months": [],
                "conceptos": defaultdict(Decimal)
            }
        )

        for debt in debts:

            year = debt.period.year

            yearly[year]["total"] += debt.amount
            yearly[year]["months"].append(debt.period.month)

            for detail in debt.details.all():
                yearly[year]["conceptos"][detail.concept.system_key] += detail.amount

        items = []

        for year, data in yearly.items():

            items.append({
                "type": "consumption",
                "year": year,
                "from_month": min(data["months"]),
                "to_month": max(data["months"]),
                "description": "Consumo de agua",
                "conceptos": dict(data["conceptos"]),
                "total": float(data["total"]),
                "sort_date": date(year, 1, 1)
            })

        ####################################################
        # SERVICE CHARGE
        ####################################################

        service_charges = (
            ServiceCharge.objects
            .filter(
                customer_id=customer_id,
                status="pending",
                is_refinanced=False
            )
            .select_related("concept")
            .order_by("created_at")
        )

        for charge in service_charges:

            items.append({

                "type": "service",

                "id": charge.id,

                "description": charge.description,

                "created_at": charge.created_at,

                "concept": {
                    "id": charge.concept.id,
                    "code": charge.concept.code,
                    "name": charge.concept.name,
                    "system_key": charge.concept.system_key
                },

                # para que el html sea igual
                "year": None,
                "from_month": None,
                "to_month": None,
                "conceptos": {},

                "total": float(charge.amount),

                "sort_date": charge.created_at.date()

            })

        ####################################################
        # ORDENAR
        ####################################################

        items = sorted(
            items,
            key=lambda x: x["sort_date"]
        )

        ####################################################
        # TOTAL
        ####################################################

        grand_total = sum(
            item["total"] for item in items
        )

        return Response({

            "items": items,

            "grand_total": grand_total

        })

class RefinancingInstallmentViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = RefinancingInstallment.objects.all()
    serializer_class = RefinancingInstallmentSerializer
  
    def get_queryset(self):

        queryset = super().get_queryset()

        customer_id = self.request.query_params.get('customer')
        paid = self.request.query_params.get('paid')

        if customer_id:
            queryset = queryset.filter(
                refinancing__customer_id=customer_id  # 🔥 clave
            )

        if paid is not None:
            queryset = queryset.filter(paid=(paid == 'true'))

        return queryset.order_by('number')

    @action(detail=True,methods=['patch'],url_path='change-paid')
    @transaction.atomic
    def change_paid(self, request, pk=None):

        installment = self.get_object()
        paid = request.data.get('paid')

        if paid is None:
            return Response(
                {
                    "error": "Debe enviar el campo 'paid'."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        if not isinstance(paid, bool):
            return Response(
                {
                    "error": (
                        "El campo 'paid' debe ser un valor booleano "
                        "(true o false)."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Actualizar cuota
        installment.paid = paid
        installment.save(update_fields=['paid'])

        # Actualizar estado general del refinanciamiento
        refinancing = installment.refinancing

        all_paid = not refinancing.installment_details.filter(
            paid=False
        ).exists()

        refinancing.paid = all_paid
        refinancing.save(update_fields=['paid'])

        return Response(
            {
                "message": (
                    "Cuota marcada como pagada correctamente."
                    if paid
                    else "Pago de la cuota retirado correctamente."
                ),
                "installment": {
                    "id": installment.id,
                    "number": installment.number,
                    "paid": installment.paid
                },
                "refinancing": {
                    "id": refinancing.id,
                    "paid": refinancing.paid
                }
            },
            status=status.HTTP_200_OK
        )

class InvoiceViewSet(TenantSafeMixin, viewsets.ModelViewSet):

    queryset = Invoice.objects.all().order_by('-id')
    serializer_class = InvoiceSerializer
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend,filters.SearchFilter]
    filterset_fields = ['status']  
    search_fields = ['customer__codigo', 'customer__full_name', 'customer__number','code']
   
    permission_classes = [TenantPaymentCreatePermission, IsNotReadOnly]

    @action(detail=True, methods=['get'], url_path='ticket')
    def ticket_pdf(self, request, pk=None, **kwargs):

        invoice = get_object_or_404(Invoice, id=pk)

        payments_debts = invoice.invoice_debts.select_related('debt').order_by('debt__period')

        payments_concepts = invoice.invoice_concepts.select_related('concept').order_by('concept__code')

        payments_installments = invoice.invoice_installments.select_related('installment__refinancing').order_by('installment__number')

        company = Company.objects.first()

        # Obtener tipo de facturacion
        billing_type = invoice.customer.billing_type

        if request.tenant.schema_name == "chilca":

            billing_labels = {
                    'both': 'Serv. Agua y Desagüe',
                    'water': 'Serv. Agua',
                    'sewer': 'Serv. Desagüe',
            }

            service_label = billing_labels.get(
                    billing_type,
                    'Servicio'
            )

        else:
            
            service_label = 'Pago de Consumo'

        logo_path = None

        if company and company.ruc:

            logo_path = request.build_absolute_uri(
                f"/media/{company.ruc}.jpeg"
            )

        ticket_items = []


        for item in payments_debts:
            details = [
                {
                    "label": detail.concept.name,
                    "amount": detail.amount,
                }
                for detail in item.debt.details.select_related("concept").all()
            ]

            ticket_items.append({
                "description": f"{service_label} - {item.debt.period:%b %Y}",
                "details": details,
                "total": item.total,
            })

        for item in payments_concepts:
            description = item.concept.name
            if item.description:
                description += f" - {item.description}"

            ticket_items.append({
                "description": description,
                "details": [{"label": f"Código: {item.concept.code}"}],
                "total": item.total,
            })

        for item in payments_installments:
            cuota = item.installment

            ticket_items.append({
                "description": f"Fraccionamiento #{cuota.refinancing_id} - Cuota {cuota.number}",
                "details": [
                    {"label": f"Vence: {cuota.due_date:%d/%m/%Y}"}
                ],
                "total": item.total,
            })
                    
        context = {
            "invoice": invoice,
            "customer": invoice.customer,
            "ticket_items": ticket_items,
            "service_label": service_label,
            "company_name": company.name if company else "",
            "company_ruc": company.ruc if company else "",
            "company_logo": logo_path,
        }

        template = get_template('agua/invoice.html')
        html_string = template.render(context)

        pdf_buffer = io.BytesIO()

        HTML(
            string=html_string,
            base_url=request.build_absolute_uri()
        ).write_pdf(pdf_buffer)

        file_name = f"ticket_{invoice.id}.pdf"

        pdf_buffer.seek(0)

        response = HttpResponse(
            pdf_buffer.read(),
            content_type="application/pdf"
        )

        response["Content-Disposition"] = (
            f'inline; filename="{file_name}"'
        )

        return response

    @action(detail=True, methods=['get'], url_path='ticket-a5')
    def ticket_pdf_a5(self, request, pk=None, **kwargs):

        invoice = get_object_or_404(Invoice, id=pk)

        payments_debts = invoice.invoice_debts.select_related('debt').order_by('debt__period')

        payments_concepts = invoice.invoice_concepts.select_related('concept').order_by('concept__code')

        payments_installments = invoice.invoice_installments.select_related('installment__refinancing').order_by('installment__number')

        company = Company.objects.first()

        # Obtener tipo de facturacion
        billing_type = invoice.customer.billing_type

        if request.tenant.schema_name == "chilca":

            billing_labels = {
                    'both': 'Serv. Agua y Desagüe',
                    'water': 'Serv. Agua',
                    'sewer': 'Serv. Desagüe',
            }

            service_label = billing_labels.get(
                    billing_type,
                    'Servicio'
            )

        else:
            
            service_label = 'Pago de Consumo'
            
        logo_path = None

        if company and company.ruc:

            logo_path = request.build_absolute_uri(
                f"/media/{company.ruc}.jpeg"
            )

        ticket_items = []


        for item in payments_debts:
            details = [
                {
                    "label": detail.concept.name,
                    "amount": detail.amount,
                }
                for detail in item.debt.details.select_related("concept").all()
            ]

            ticket_items.append({
                "description": f"{service_label} - {item.debt.period:%b %Y}",
                "details": details,
                "total": item.total,
            })

        for item in payments_concepts:
            description = item.concept.name
            if item.description:
                description += f" - {item.description}"

            ticket_items.append({
                "description": description,
                "details": [{"label": f"Código: {item.concept.code}"}],
                "total": item.total,
            })

        for item in payments_installments:
            cuota = item.installment

            ticket_items.append({
                "description": f"Fraccionamiento #{cuota.refinancing_id} - Cuota {cuota.number}",
                "details": [
                    {"label": f"Vence: {cuota.due_date:%d/%m/%Y}"}
                ],
                "total": item.total,
            })
                    
        context = {
            "invoice": invoice,
            "customer": invoice.customer,
            "ticket_items": ticket_items,
            "service_label": service_label,
            "company_name": company.name if company else "",
            "company_ruc": company.ruc if company else "",
            "company_logo": logo_path,
        }
        
        template = get_template('agua/invoice_a5.html')
        html_string = template.render(context)

        pdf_buffer = io.BytesIO()
   
        HTML(string=html_string, base_url=request.build_absolute_uri()).write_pdf(
            pdf_buffer
        )

        file_name = f"ticket_{invoice.id}.pdf"
        pdf_buffer.seek(0)
        response = HttpResponse(pdf_buffer.read(), content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="{file_name}"'
        return response

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        invoice = self.get_object()
        invoice.cancel()
        return Response({"message": "Factura anulada"}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'])
    def preview_sheets(self, request):

        file = request.FILES.get("file")

        excel_file = pd.ExcelFile(file)

        return Response({
            "sheets": excel_file.sheet_names
        })

class CashConceptViewSet(TenantSafeMixin, viewsets.ModelViewSet):

    queryset = CashConcept.objects.all().order_by('id')
    serializer_class = CashConceptSerializer

    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter
    ]

    search_fields = ['name']

    filterset_fields = ['is_master', 'is_master_view', 'state']

class CategoryViewSet(TenantSafeMixin,viewsets.ModelViewSet):
    
    permission_classes = [IsAuthenticated]
    serializer_class = CategorySerializer
    queryset = Category.objects.all() 

    def get_queryset(self):

        return Category.objects.filter(state=True).order_by('id')

    @action(detail=False, methods=['post'])
    def import_excel(self, request):

        file = request.FILES.get('file')

        if not file:

            return Response({'error': 'No se proporciono un archivo.'}, status=status.HTTP_400_BAD_REQUEST)

        try:

            extension = os.path.splitext(file.name)[1].lower()

            if extension == ".xls":

                df = pd.read_excel(file, engine="xlrd", dtype={'codigo': str})

            elif extension == ".xlsx":

                df = pd.read_excel(file, engine="openpyxl", dtype={'codigo': str})

            else:

                return Response({'error': 'Formato no soportado. Solo .xls o .xlsx'}, status=status.HTTP_400_BAD_REQUEST)

        except Exception as e:

            return Response({'error': f'Error al leer el archivo: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)

        for index, row in df.sort_values(by='codigo').iterrows():

            codigo = str(row.get('codigo')).zfill(2)  # Siempre 2 dígitos
            descrip = row.get('descrip')
            agua = row.get('agua')

            # Crear o actualizar registro
            Category.objects.update_or_create(
                codigo=codigo,
                defaults={
                    'name': descrip,
                    'price_water': agua,
                    'price_sewer': 0,
                    'has_meter': False  
                }
            )

            print(f"Importado: {codigo} - {descrip} - {agua}")


        return Response({"message":"ubicacion cargada"}, status=status.HTTP_200_OK)

class ViaViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = Via.objects.all().order_by('id')
    serializer_class = ViaSerializer
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name']
    ordering_fields = ['name']

    @action(detail=False, methods=['post'])
    def import_excel(self, request):

        file = request.FILES.get('file')

        if not file:

            return Response({'error': 'No se proporciono un archivo.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
        
            df = pd.read_excel(
                    file,
                    engine='openpyxl',
                    dtype={
                        'tipo_dir': str,
                        'codigo': str
                    })

        except Exception as e:

            return Response({'error': f'Error al leer el archivo: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)

        # for index, row in df.sort_values(by='tipo_dir').iterrows():

        #     name = row.get('abrv')
        #     codigo = str(row.get('tipo_dir')).zfill(2)  # Siempre 2 dígitos

        #     if Via.objects.filter(codigo=codigo).exists():
        #         continue

        #     via = Via(name=name, codigo=codigo)
        #     via.save()

        df = df.sort_values(by=['codigo'], ascending=True)
        for index, row in df.iterrows():

            codigo = str(row.get('codigo') or '').strip()
            name = str(row.get('nombre') or '').strip()
            codigo_via = int(row.get('tipo_dir'))

            print(codigo, name, codigo_via)

            if not name or not codigo_via:
                
               print(f'Fila {index + 2}: calle invalida (nombre o id_via vacio)')
               continue

            try:

                via = Via.objects.get(pk=codigo_via)

            except Via.DoesNotExist:

                print(f'Fila {index + 2}: via con codigo {codigo_via} no existe (para la calle "{name}")')

                continue

            # if Calle.objects.filter(name=name, via=via).exists():

            #     print(f'Fila {index + 2}: ya existe la calle "{name}" en la via {via.name}')
            #     continue

            calle = Calle(name=name, via=via, codigo=codigo)
            calle.save()

        return Response({"message":"ubicacion cargada"}, status=status.HTTP_200_OK)

class CalleViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = Calle.objects.select_related('via').all().order_by('id')
    serializer_class = CalleSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['via']  # permite filtrar por tipo_via id
    search_fields = ['codigo','name']

class CompanyViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = Company.objects.all()
    serializer_class = CompanySerializer

class CashOutflowViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = CashOutflow.objects.all().order_by('-id')
    serializer_class = CashOutflowSerializer
    pagination_class = CustomPagination

class ConfigViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    authentication_classes = []
    permission_classes = []

    queryset = Config.objects.all().order_by('-id')
    serializer_class = ConfigSerializer
    pagination_class = CustomPagination

class MorosidadViewSet(TenantSafeMixin, viewsets.ModelViewSet):

    serializer_class = MorosidadSerializer
    pagination_class = CustomPagination

    @action(detail=False, methods=["get"], url_path="moroso")
    def overdue(self, request):

        zona_id = request.query_params.get("zona")
        min_months = int(request.query_params.get("min_months", 1))

        queryset = get_morosos_queryset(zona_id, min_months).order_by('codigo')

        page = self.paginate_queryset(queryset)
        serializer = self.get_serializer(page, many=True)
        return self.get_paginated_response(serializer.data)

    @action(detail=False, methods=["get"], url_path="export-excel")
    def export_excel(self, request):

        zona_id = request.query_params.get("zona")
        min_months = int(request.query_params.get("min_months", 1))

        queryset = get_morosos_queryset(zona_id, min_months).order_by('codigo')

        data = []

        for obj in queryset:
       
            data.append({
                "Código": obj.codigo,
                "Cliente": obj.full_name,
                "Dirección": obj.address,
                "Meses Deuda": obj.unpaid_months or 0,
                "Total Deuda": obj.total_debt or 0,
                "Corte Pendiente": "Sí" if obj.has_pending_cut else "No",
                "Corte Ejecutado": "Sí" if obj.has_executed_cut else "No",
            })

        df = pd.DataFrame(data)

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = 'attachment; filename="morosidad.xlsx"'

        with pd.ExcelWriter(response, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Morosidad')

            ws = writer.sheets['Morosidad']

            # 🔥 AUTOAJUSTAR COLUMNAS
            for col in ws.columns:
                max_length = 0
                col_letter = col[0].column_letter

                for cell in col:
                    try:
                        if cell.value:
                            max_length = max(max_length, len(str(cell.value)))
                    except:
                        pass

                ws.column_dimensions[col_letter].width = max_length + 2

            # 🔥 HEADER EN NEGRITA
            from openpyxl.styles import Font
            for cell in ws[1]:
                cell.font = Font(bold=True)

            # 🔥 FORMATO MONEDA
            for row in ws.iter_rows(min_row=2, min_col=6, max_col=6):
                for cell in row:
                    cell.number_format = '#,##0.00'

            # 🔥 FORMATO FECHA
            for row in ws.iter_rows(min_row=2, min_col=7, max_col=7):
                for cell in row:
                    cell.number_format = 'YYYY-MM-DD'

        return response

    @action(detail=False, methods=["get"], url_path="export-pdf")
    def export_pdf(self, request):

        zona_id = request.query_params.get("zona", None)
        min_months = int(request.query_params.get("min_months", 1))

        MAX_ROWS = 1000
        
        zona = None

        if zona_id:

            try:

                zona = Zona.objects.get(pk=zona_id)

            except Zona.DoesNotExist:

                return Response({
                    "error": "La zona no existe."
                }, status=status.HTTP_404_NOT_FOUND)

        queryset = get_morosos_queryset(zona_id, min_months).order_by('codigo')

        # ✅ TOTAL REAL
        total = 1000

        # 🚨 VALIDACIÓN REAL
        if total > MAX_ROWS:
            return Response({
                "error": f"El reporte PDF excede el límite ({MAX_ROWS} registros).",
                "suggestion": "Use Excel para grandes volúmenes."
            }, status=status.HTTP_400_BAD_REQUEST)

        # ✅ SIN CORTE OCULTO
        data = [
            {
                "codigo": obj.codigo,
                "nombre": obj.full_name,
                "address" : obj.address,
                "meses": obj.unpaid_months or 0,
                "deuda": obj.total_debt or 0,
                "pendiente": "Sí" if obj.has_pending_cut else "No",
                "ejecutado": "Sí" if obj.has_executed_cut else "No",
            }
            for obj in queryset[:1000]
        ]

        html_string = render_to_string(
            "morosidad/morosidad_report.html",
            {
                "data": data,
                "total": total,
                "zona": zona.name if zona else "Todas",
                "min_months": min_months,
                "fecha": now().strftime("%d/%m/%Y %H:%M")
            }
        )

        response = HttpResponse(content_type='application/pdf')

        # 👇 puedes elegir
        response['Content-Disposition'] = 'attachment; filename="morosidad.pdf"'
        # response['Content-Disposition'] = 'inline; filename="morosidad.pdf"'

        HTML(string=html_string).write_pdf(response)

        return response

class CutBatchViewSet(TenantSafeMixin, viewsets.ModelViewSet):

    queryset = CutBatch.objects.all().order_by('-id')
    serializer_class = CutBatchSerializer
    pagination_class = CustomPagination

    @action(detail=True, methods=["get"])
    def cuts(self, request, pk=None):

        batch = self.get_object()

        cuts = batch.cuts.select_related('customer').order_by(
            'customer__sector',
            'customer__calle',
            'customer__nro'
        )

        serializer = ServiceCutSerializer(cuts, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["get"])
    def export_pdf(self, request, pk=None):

        batch = self.get_object()

        cuts = (
            ServiceCut.objects
            .filter(batch=batch)
            .select_related(
                "customer",
                "customer__calle",
                "customer__zona",
                "customer__manzana"
            )
            .prefetch_related(
                Prefetch(
                    "customer__meterassignment_set",
                    queryset=MeterAssignment.objects.filter(
                        is_active=True
                    ).select_related("meter"),
                    to_attr="active_assignments"
                )
            )
            .annotate(

                # ==========================================
                # TOTALES
                # ==========================================

                total_debt=Sum(
                    "customer__debts__amount",
                    filter=Q(customer__debts__paid=False)
                ),

                unpaid_months=Count(
                    "customer__debts__id",
                    filter=Q(customer__debts__paid=False),
                    distinct=True
                ),

                # ==========================================
                # ORDENAMIENTO
                # ==========================================

                mz_number=Cast(
                    "customer__manzana__codigo",
                    IntegerField()
                ),

                predio_number=Cast(
                    "customer__predio",
                    IntegerField()
                ),
            )
            .prefetch_related("debts")
            .order_by(
                "customer__sector",
                "mz_number",
                "predio_number",
            )
        )

        html_string = render_to_string("cut_batch/cut_batch.html", {
            "cuts": cuts,
            "date": batch.scheduled_date,
            "zona": batch.sector or "-",
            "batch": batch
        })

        html = HTML(string=html_string, base_url=request.build_absolute_uri())
        pdf = html.write_pdf()

        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="padron_corte_{batch.id}.pdf"'

        return response

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()

        if instance.cuts.filter(status="executed").exists():
            raise ValidationError({
                "error": "No se puede eliminar el padrón porque tiene cortes ejecutados."
            })

        self.perform_destroy(instance)

        return Response(status=204)

class ServiceCutViewSet(TenantSafeMixin,viewsets.ModelViewSet):

    queryset = ServiceCut.objects.all().order_by('-id')
    serializer_class = ServiceCutSerializer
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend,filters.SearchFilter]

    filterset_fields = ['status']  

    def _build_cut_queryset(self, status):

        return (
            self.filter_queryset(self.get_queryset())
            .filter(status=status)
            .select_related('customer')
            .prefetch_related('debts')
            .order_by('customer__codigo')
        )
 
    #  GENERAR PADRÓN
    @action(detail=False, methods=["post"])
    def create_batch(self, request):

        zone = request.data.get("zona")
        name = request.data.get("name")
        sector = request.data.get("sector")
        scheduled_date = request.data.get("scheduled_date")
        min_months = int(request.data.get("min_months", 1))
 
        with transaction.atomic():

            queryset = get_morosos_queryset(zone, min_months,'active')

            customers = queryset.prefetch_related(
                Prefetch(
                    'debts',
                    queryset=Debt.objects.filter(paid=False),
                    to_attr='pending_debts'
                )
            )

            if not customers.exists():

                return Response({
                    "error": "No se encontrado clientes"
                }, status=404)


            customer_ids = list(customers.values_list('id', flat=True))

            existing_customers = set(
                ServiceCut.objects.filter(
                    customer_id__in=customer_ids,
                    status="pending"
                ).values_list("customer_id", flat=True)
            )

            # 🔥 filtrar clientes válidos
            valid_customers = [
                customer for customer in customers
                if customer.id not in existing_customers
            ]

            # ❌ evitar batch vacío
            if not valid_customers:
                return Response({ "error": "Todos los clientes ya estan en proceso"}, status=400)

            # ✅ recién aquí creas el batch
            batch = CutBatch.objects.create(
                name=name,
                zone=zone,
                sector=sector,
                scheduled_date=scheduled_date
            )

            created = []

            for customer in customers:

                if customer.id in existing_customers:
                    
                    continue

                debts = customer.pending_debts

                cut = ServiceCut.objects.create(
                    customer=customer,
                    scheduled_date=scheduled_date,
                    batch=batch,
                    created_by=request.user.id
                )

                cut.debts.set(debts)
                created.append(cut.id)

        return Response({
            "batch_id": batch.id,
            "created": len(created)
        })
  
    @action(detail=True, methods=["post"])
    def execute(self, request, pk=None):

        cut = self.get_object()

        # validar estado
        if cut.status != "pending":
            return Response({
                "error": "El corte no está pendiente"
            }, status=400)

        try:
            cut.execute_cut(
                user_id=request.user.id,
                result=request.data.get("result", "executed"),
                observation=request.data.get("observation")
            )

            # 🔥 actualizar estado del batch
            batch = cut.batch
            if batch:
                pending_exists = batch.cuts.filter(status="pending").exists()

                if pending_exists:
                    batch.status = "in_progress"
                else:
                    batch.status = "completed"

                batch.save()

            # 🔥 devolver instancia actualizada
            serializer = self.get_serializer(cut)

            return Response(serializer.data)

        except Exception as e:
            return Response({"error": str(e)}, status=500)

    @action(detail=False, methods=["get"], url_path="report-excel")
    def report_excel(self, request):

        status_param = request.query_params.get("status")
        print(status_param)

        queryset = self._build_cut_queryset(status_param)

        data = []

        for obj in queryset:

            data.append({
                "Código": obj.customer.codigo,
                "Cliente": obj.customer.full_name,
                "Dirección": obj.customer.address,
                "Sector": obj.customer.sector,
                "Estado Corte": obj.status,
                "Motivo": obj.reason,
                "Fecha Programada": obj.scheduled_date,
                "Fecha Ejecución": obj.execution_date,
            })

        df = pd.DataFrame(data)

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )

        filename = f"cortes_{status_param or 'todos'}.xlsx"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        with pd.ExcelWriter(response, engine='openpyxl') as writer:
            df.to_excel(writer, index=False, sheet_name='Cortes')

            ws = writer.sheets['Cortes']

            # auto width
            for col in ws.columns:
                max_length = max(len(str(cell.value)) if cell.value else 0 for cell in col)
                ws.column_dimensions[col[0].column_letter].width = max_length + 2

        return response

    @action(detail=False, methods=["get"], url_path="report-pdf")
    def report_pdf(self, request):

        MAX_ROWS = 1000
        status_param = request.query_params.get("status")
        status_display = dict(ServiceCut.STATUS_CHOICES).get(status_param, status_param)

        queryset = self._build_cut_queryset(status_param)

        total = queryset.count()

        if total > MAX_ROWS:
            return Response({
                "error": f"El PDF excede el límite ({MAX_ROWS})",
                "suggestion": "Use Excel para grandes volúmenes"
            }, status=status.HTTP_400_BAD_REQUEST)

        data = [
            {
                "codigo": obj.customer.codigo,
                "nombre": obj.customer.full_name,
                "direccion": obj.customer.address,
                "sector": obj.customer.sector,
                "estado_cliente": obj.customer.state,
                "estado_corte": obj.get_status_display(),
                "motivo": obj.reason,
                "fecha_prog": obj.scheduled_date,
                "fecha_ejec": obj.execution_date,
                "deudas": obj.debts.count(),
            }
            for obj in queryset
        ]

        html_string = render_to_string("service_cut/report.html", {
            "data": data,
            "total": total,
            "status": status_display  
        })

        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="cortes_{status_param}.pdf"'

        HTML(string=html_string).write_pdf(response)

        return response

class DashboardSummaryAPIView(TenantSafeMixin, APIView):

    def get(self, request):

        today = date.today()
        month_start = today.replace(day=1)

        # 1️⃣ Clientes totales
        total_customers = Customer.objects.count()

        # 2️⃣ Clientes con deuda
        customers_with_debt = (
            Debt.objects
            .filter(paid=False)
            .values('customer')
            .distinct()
            .count()
        )

        # 3️⃣ Recaudación del mes
        monthly_revenue = (
            InvoicePayment.objects
            .filter(created_at__date__gte=month_start)
            .aggregate(total=Sum('total'))['total'] or 0
        )

        # 4️⃣ Recaudación del día
        daily_revenue = (
            InvoicePayment.objects
            .filter(created_at__date=today)
            .aggregate(total=Sum('total'))['total'] or 0
        )

        # 5️⃣ Top 5 clientes con más deuda
        top_debtors = (
            Debt.objects
            .filter(paid=False)
            .values(
                'customer__id',
                'customer__full_name'
            )
            .annotate(total_debt=Sum('amount'))
            .order_by('-total_debt')[:5]
        )

        weekly_income = []

        for i in range(4, 0, -1):
            start_week = today - timedelta(days=i * 7)
            end_week = start_week + timedelta(days=6)

            total = (
                InvoicePayment.objects
                .filter(
                    created_at__date__gte=start_week,
                    created_at__date__lte=end_week
                )
                .aggregate(total=Sum('total'))['total'] or 0
            )

            weekly_income.append({
                "label": f"Semana {5 - i}",
                "total": float(total)
            })

        # 6️⃣ Deuda por zona
        debt_by_zone = (
            Debt.objects
            .filter(paid=False, customer__zona__isnull=False)
            .values(
                'customer__zona__id',
                'customer__zona__name'
            )
            .annotate(total_debt=Sum('amount'))
            .order_by('-total_debt')
        )

        # Total deuda pendiente
        total_debt = (
            Debt.objects
            .filter(paid=False)
            .aggregate(total=Sum('amount'))['total'] or 0
        )

        # Total recaudado (histórico)
        total_collected = (
            Invoice.objects
            .aggregate(total=Sum('total'))['total'] or 0
        )


        return Response({
            "cards": [
                {
                    "title": "Clientes Totales",
                    "icono" : "fa-solid fa-users",
                    "value": total_customers,
                },
                {
                    "title": "Clientes con Deuda",
                    "icono" : "fa-solid fa-user-slash",
                    "value": customers_with_debt,
                },
                {
                    "title": "Recaudación del Mes",
                    "icono" : "fa-solid fa-chart-line",          
                    "value": f"S/ {monthly_revenue}",
                },
                {
                    "title": "Recaudación del Día",
                    "icono" : "fa-solid fa-calendar-day",  
                    "value": f"S/ {daily_revenue}",
                },
            ],

            "top_debtors": top_debtors,
            "weekly_income": weekly_income,
            "charts": {
                "weekly_income": weekly_income,
                "debt_by_zone": debt_by_zone
            },
            "financial_comparison": {
                "debt": float(total_debt),
                "collected": float(total_collected)
            },
        })

class ProcessPayment(TenantSafeMixin, APIView):

    authentication_classes = []
    permission_classes = []

    def post(self, request):

        sdk = mercadopago.SDK(settings.MP_ACCESS_TOKEN)

        payment_data = {
            "transaction_amount": float(request.data["transaction_amount"]),
            "installments": int(request.data["installments"]),  # normalmente 1
            "token": request.data["token"],
            "payment_method_id": request.data["payment_method_id"],
            "issuer_id": request.data.get("issuer_id"),
            "description": "Pago servicio de agua",
            "payer": {
                "email": request.data["payer"]["email"],
                "identification": request.data["payer"].get("identification")
            },
            "additional_info": {
                "items": [
                    {
                        "id": "SERV-AGUA",
                        "title": "Servicio de agua potable",
                        "category_id": "utilities",
                        "quantity": 1,
                        "unit_price": float(request.data["transaction_amount"])
                    }
                ]
            },
            "external_reference": request.data["external_reference"],
            "metadata": {
                "tenant": request.data["tenant_schema"],
                "customer_id": request.data["customer_id"],
                "debt_ids": request.data["debt_ids"],
            }

        }

        payment_response = sdk.payment().create(payment_data)
        payment = payment_response["response"]

        return Response(payment)
    
class ProcessPaymentYape(TenantSafeMixin, APIView):

    authentication_classes = []
    permission_classes = []

    def post(self, request):

        sdk = mercadopago.SDK(settings.MP_ACCESS_TOKEN)
        token = request.data.get("token")
        amount = request.data.get("amount")

        request_options = mercadopago.config.RequestOptions()
        request_options.custom_headers = {
            "X-Idempotency-Key": str(uuid.uuid4())
        }

        payment_data = {
            "description": "Pago servicio agua",
            "payment_method_id": "yape",
            "token": token,
            "transaction_amount": float(amount),
            "installments": 1,
            "notification_url": settings.MP_WEBHOOK_URL,
            "external_reference": request.data["external_reference"],
            "metadata": {
                "tenant": request.data["tenant_schema"],
                "customer_id": request.data["customer_id"],
                "debt_ids": request.data["debt_ids"],
            },
            "payer": {
                "email": "pablo_joseph01@hotmail.com"
            },
        }

        payment_response = sdk.payment().create(
            payment_data,
            request_options
        )

        return Response(payment_response["response"])
    
class PaymentStatusView(TenantSafeMixin, APIView):
    
    authentication_classes = []
    permission_classes = []

    def get(self, request, payment_id):

        pay = Pay.objects.filter(payment_id=payment_id).first()

        if not pay:

            return Response({"status": "not_found"}, status=404)

        data = {
            "status": pay.status,
            "processed": pay.processed
        }

        if pay.processed:
        
            invoice = Invoice.objects.filter(payment_reference=pay.payment_id).first()

            if invoice:

                data.update({

                    "id": invoice.id,
                    "code" : invoice.code

                })

        return Response(data)

class DebtRefinancingViewSet(TenantSafeMixin, viewsets.ModelViewSet):

    queryset = DebtRefinancing.objects.all().select_related('customer').prefetch_related('installment_details')
    serializer_class = DebtRefinancingSerializer
    filter_backends = [DjangoFilterBackend,filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['customer','paid']
    search_fields = ['customer__full_name']
    ordering = ['-id']

    @action(detail=True, methods=['get'])
    def report(self, request, pk=None):

        tenant = request.tenant.schema_name
        company = Company.objects.first()
        logo_url = request.build_absolute_uri(settings.MEDIA_URL + f'{company.ruc}.jpeg')
        refinancing = self.get_object()

        template = None

        if tenant == 'chilca':

            template = 'refinancing/report.html'

        else:

     
            template = 'refinancing/pangoa.html'

     
        installments = refinancing.installment_details.all()
        html_string = render_to_string(template,

            {
                'ref': refinancing,
                'installments': installments,
                'logo_url': logo_url,
              
            }

        )

        html = HTML(
            string=html_string,
            base_url=request.build_absolute_uri('/')
        )

        pdf_file = html.write_pdf()

        response = HttpResponse(pdf_file, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename=refinanciamiento_{refinancing.id}.pdf'

        return response

    @action(detail=False, methods=['get'])
    def resumen(self, request):

        refinancings = self.get_queryset()

        total_refinanced = refinancings.aggregate(
            total=Sum('total_amount_with_interest')
        )['total'] or 0

        total_pending = RefinancingInstallment.objects.filter(
            paid=False
        ).aggregate(
            total=Sum('total_amount')
        )['total'] or 0

        total_paid = RefinancingInstallment.objects.filter(
            paid=True
        ).aggregate(
            total=Sum('total_amount')
        )['total'] or 0

        total_installments_pending = (
            RefinancingInstallment.objects.filter(
                paid=False
            ).count()
        )

        total_installments_paid = (
            RefinancingInstallment.objects.filter(
                paid=True
            ).count()
        )

        return Response({

            "total_refinancings": refinancings.count(),

            "total_refinanced": total_refinanced,

            "total_paid": total_paid,

            "total_pending": total_pending,

            "installments_paid":
                total_installments_paid,

            "installments_pending":
                total_installments_pending

        })


        installment_id = request.data.get(
            'installment_id'
        )

        installment = get_object_or_404(

            RefinancingInstallment,

            id=installment_id,

            refinancing_id=pk

        )

        installment.paid = True

        installment.save()

        ####################################################
        # VALIDAR SI TODO ESTA PAGADO
        ####################################################

        refinancing = installment.refinancing

        pending = refinancing.installments.filter(
            paid=False
        ).exists()

        if not pending:

            refinancing.paid = True

            refinancing.save()

        return Response({

            "message": "Cuota pagada correctamente"

        })

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        refinancing = self.get_object()

        # Verificar si existe alguna cuota pagada
        has_paid_installments = refinancing.installment_details.filter(
            paid=True
        ).exists()

        if has_paid_installments:
            return Response(
                {
                    "error": (
                        "No se puede eliminar el refinanciamiento "
                        "porque tiene una o más cuotas pagadas."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        # Restaurar los servicios relacionados
        # Restaurar servicios
        if refinancing.type in ['service', 'mixed']:

            service_charge_ids = refinancing.service_details.values_list(
                'service_charge_id',
                flat=True
            )

            ServiceCharge.objects.filter(
                id__in=service_charge_ids
            ).update(
                status='pending',
                is_refinanced=False
            )

        # Restaurar deudas
        if refinancing.type in ['debt', 'mixed']:

            debt_ids = refinancing.details.exclude(
                debt_id__isnull=True
            ).values_list(
                'debt_id',
                flat=True
            )

            Debt.objects.filter(
                id__in=debt_ids
            ).update(
                is_refinanced=False
            )

        # Por CASCADE se eliminan automáticamente:
        # - RefinancingInstallment
        # - DebtRefinancingDetail
        # - ServiceRefinancingDetail
        refinancing.delete()

        return Response(
            {
                "message": "Refinanciamiento eliminado correctamente."
            },
            status=status.HTTP_200_OK
        )

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def update_installments(self, request, pk=None):

        refinancing = self.get_object()

        installments = request.data.get("installments", [])

        if not installments:
            raise ValidationError({
                "installments": "Debe enviar las cuotas."
            })

        details = {
            detail.id: detail
            for detail in refinancing.installment_details.all()
        }

        total = Decimal("0.00")

        # ==========================
        # Validaciones
        # ==========================

        for item in installments:

            detail_id = item.get("id")

            if detail_id not in details:
                raise ValidationError(
                    f"La cuota {detail_id} no pertenece a este refinanciamiento."
                )

            detail = details[detail_id]

            if detail.paid:
                raise ValidationError(
                    f"La cuota N.° {detail.number} ya fue pagada y no puede modificarse."
                )

            try:
                amount = Decimal(str(item.get("total_amount")))
            except Exception:
                raise ValidationError(
                    f"Monto inválido en la cuota N.° {detail.number}."
                )

            if amount <= 0:
                raise ValidationError(
                    f"El monto de la cuota N.° {detail.number} debe ser mayor a cero."
                )

            if not item.get("due_date"):
                raise ValidationError(
                    f"Debe ingresar la fecha de vencimiento de la cuota N.° {detail.number}."
                )

            total += amount

        total = total.quantize(Decimal("0.01"))
        paid_total = (
            refinancing.installment_details
            .filter(paid=True)
            .aggregate(total=Sum("total_amount"))["total"]
            or Decimal("0.00")
        )

        pending_total = (
            refinancing.total_amount_with_interest - paid_total
        ).quantize(Decimal("0.01"))

        if total != pending_total:
            raise ValidationError({
                "total": (
                    f"La suma de las cuotas pendientes ({total}) "
                    f"debe ser igual al saldo pendiente ({pending_total})."
                )
            })

        # ==========================
        # Guardar cambios
        # ==========================

        for item in installments:

            detail = details[item["id"]]

            detail.total_amount = Decimal(str(item["total_amount"]))
            detail.due_date = item["due_date"]

            detail.save(update_fields=[
                "total_amount",
                "due_date"
            ])

        return Response({
            "success": True,
            "message": "Las cuotas fueron actualizadas correctamente."
        })

class AtypicalConsumptionReportExcelView(TenantSafeMixin, APIView):

    HIGH_FACTOR = Decimal("1.8")
    LOW_FACTOR = Decimal("0.4")

    def get(self, request):

        period = request.GET.get("period")

        if not period:

            return Response(
                {"error": "Debe enviar el periodo"},
                status=400
            )

        zona = request.GET.get("zona")
        category = request.GET.get("category")

        queryset = (
            Reading.objects
            .filter(
                period=period,
                customer__state="active",
                customer__status=True,
            )
            .select_related(
                "customer",
                "customer__zona",
                "customer__category"
            )
            .order_by(
                "customer__zona__name",
                "customer__full_name"
            )
        )
        
        # =====================================================
        # CLIENTES NO LECTURADOS
        # =====================================================

        read_customer_ids = queryset.values_list(
            "customer_id",
            flat=True
        )

        not_read_queryset = Customer.objects.filter(
            has_meter=True,
            status=True,
            state="active",
        ).exclude(
            id__in=read_customer_ids
        )

        if zona:

            queryset = queryset.filter(customer__zona_id=zona)

        if category:

            queryset = queryset.filter(customer__category_id=category)


        # =====================================================
        # CONTENEDORES
        # =====================================================

        high_consumption = []
        low_consumption = []
        zero_consumption = []
        abrupt_variation = []
        suspicious_leaks = []
        suspended_with_consumption = []
        not_read_customers = []
        # =====================================================
        # ANALISIS
        # =====================================================

        for reading in queryset:

            customer = reading.customer

            historical = (
                Reading.objects
                .filter(
                    customer=customer,
                    period__lt=reading.period
                )
                .exclude(consumption__isnull=True)
                .order_by("-period")[:6]
            )

            avg_consumption = (
                historical.aggregate(
                    avg=Avg("consumption")
                )["avg"]
                or Decimal("0")
            )

            current = reading.consumption or Decimal("0")

            variation_percent = Decimal("0")

            if avg_consumption > 0:

                variation_percent = (
                    (
                        current - avg_consumption
                    ) / avg_consumption
                ) * 100

            # =================================================
            # DEUDA
            # =================================================

            has_debt = Debt.objects.filter(
                customer=customer,
                paid=False
            ).exists()

            base_data = {

                "codigo": customer.codigo,
                "tiene_medidor": "SI" if customer.has_meter else "NO",
                "cliente": customer.full_name,
                "zona": (
                    customer.zona.name
                    if customer.zona else "-"
                ),
                "categoria": (
                    customer.category.name
                    if customer.category else "-"
                ),
                "consumo_actual": float(current),
                "promedio": float(avg_consumption),
                "variacion": round(float(variation_percent), 2),
                "deuda": "SI" if has_debt else "NO",
                "estado": customer.state,
                "direccion": customer.address or "",
            }

            # =================================================
            # ALTO CONSUMO
            # =================================================

            if (
                avg_consumption > 0
                and current > avg_consumption * self.HIGH_FACTOR
            ):

                high_consumption.append(base_data)

            # =================================================
            # BAJO CONSUMO
            # =================================================

            elif (
                avg_consumption > 0
                and current < avg_consumption * self.LOW_FACTOR
            ):

                low_consumption.append(base_data)

            # =================================================
            # CONSUMO CERO
            # =================================================

            if current == 0:

                zero_consumption.append(base_data)

            # =================================================
            # VARIACION BRUSCA
            # =================================================

            if abs(variation_percent) >= 100:

                abrupt_variation.append(base_data)

            # =================================================
            # SUSPENDIDOS CON CONSUMO
            # =================================================

            if (customer.state in ["cut"]):

                suspended_with_consumption.append(base_data)

            # =================================================
            # POSIBLE FUGA
            # =================================================

            last_3 = list(
                Reading.objects.filter(
                    customer=customer,
                    period__lt=reading.period
                )
                .order_by("-period")[:3]
            )

            if len(last_3) == 3:

                consumptions = [
                    r.consumption for r in reversed(last_3)
                ]

                consumptions.append(current)

                if (
                    consumptions[0]
                    < consumptions[1]
                    < consumptions[2]
                    < consumptions[3]
                ):

                    suspicious_leaks.append(base_data)


        for customer in not_read_queryset:

            has_debt = Debt.objects.filter(
                customer=customer,
                paid=False
            ).exists()

            not_read_customers.append({

                "codigo": customer.codigo,

                "cliente": customer.full_name,

                "zona": (
                    customer.zona.name
                    if customer.zona else "-"
                ),

                "tiene_medidor": (
                    "SI" if customer.has_meter else "NO"
                ),

                "categoria": (
                    customer.category.name
                    if customer.category else "-"
                ),

                "consumo_actual": "",

                "promedio": "",

                "variacion": "",

                "deuda": "SI" if has_debt else "NO",

                "estado": customer.state,

                "direccion": customer.address or "",

            })
        # =====================================================
        # CREAR EXCEL
        # =====================================================

        wb = Workbook()

        # =====================================================
        # ESTILOS
        # =====================================================

        header_fill = PatternFill(
            start_color="1F4E78",
            end_color="1F4E78",
            fill_type="solid"
        )

        red_fill = PatternFill(
            start_color="FFC7CE",
            end_color="FFC7CE",
            fill_type="solid"
        )

        yellow_fill = PatternFill(
            start_color="FFF3CD",
            end_color="FFF3CD",
            fill_type="solid"
        )

        blue_fill = PatternFill(
            start_color="D9EAF7",
            end_color="D9EAF7",
            fill_type="solid"
        )

        white_font = Font(
            bold=True,
            color="FFFFFF"
        )

        # =====================================================
        # FUNCION CREAR SHEET
        # =====================================================

        def create_sheet(title, data, fill=None):

            ws = wb.create_sheet(title)

            headers = [
                "CODIGO",
                "CLIENTE",
                "ZONA",
                "TIENE_MEDIDOR",
                "CATEGORIA",
                "CONSUMO ACTUAL",
                "PROMEDIO",
                "VARIACION %",
                "DEUDA",
                "ESTADO",
                "DIRECCION",
            ]

            ws.append(headers)

            # HEADER STYLE
            for cell in ws[1]:

                cell.font = white_font
                cell.fill = header_fill

            # DATA
            for item in data:

                row = [
                    item["codigo"],
                    item["cliente"],
                    item["zona"],
                    item["tiene_medidor"],
                    item["categoria"],
                    item["consumo_actual"],
                    item["promedio"],
                    item["variacion"],
                    item["deuda"],
                    item["estado"],
                    item["direccion"],
                ]

                ws.append(row)

            # COLOR FILAS
            if fill:

                for row in ws.iter_rows(
                    min_row=2,
                    max_row=ws.max_row
                ):

                    for cell in row:

                        cell.fill = fill

            # AUTOFILTER
            ws.auto_filter.ref = ws.dimensions

            # FREEZE
            ws.freeze_panes = "A2"

            # AUTO WIDTH
            for column_cells in ws.columns:

                length = max(
                    len(str(cell.value or ""))
                    for cell in column_cells
                )

                column_letter = get_column_letter(
                    column_cells[0].column
                )

                ws.column_dimensions[
                    column_letter
                ].width = length + 5

            return ws

        # =====================================================
        # ELIMINAR HOJA DEFAULT
        # =====================================================

        wb.remove(wb.active)

        # =====================================================
        # RESUMEN
        # =====================================================

        summary = wb.create_sheet("Resumen")

        summary.append(["INDICADOR", "TOTAL"])

        summary.append([
            "Clientes analizados",
            queryset.count()
        ])

        summary.append([
            "Alto consumo",
            len(high_consumption)
        ])

        summary.append([
            "Bajo consumo",
            len(low_consumption)
        ])

        summary.append([
            "Consumo cero",
            len(zero_consumption)
        ])

        summary.append([
            "Variación brusca",
            len(abrupt_variation)
        ])

        summary.append([
            "Posible fuga",
            len(suspicious_leaks)
        ])

        summary.append([
            "Clientes no lecturados",
            len(not_read_customers)
        ])


        for cell in summary[1]:

            cell.font = white_font
            cell.fill = header_fill

        summary.freeze_panes = "A2"

        # =====================================================
        # SHEETS
        # =====================================================

        create_sheet(
            "Alto Consumo",
            high_consumption,
            red_fill
        )

        create_sheet(
            "Bajo Consumo",
            low_consumption,
            yellow_fill
        )

        create_sheet(
            "Consumo Cero",
            zero_consumption,
            blue_fill
        )

        create_sheet(
            "Variacion Brusca",
            abrupt_variation,
            yellow_fill
        )

        create_sheet(
            "Posibles Fugas",
            suspicious_leaks,
            red_fill
        )

        create_sheet(
            "No Lecturados",
            not_read_customers,
            yellow_fill
        )


        # =====================================================
        # RESPONSE
        # =====================================================

        response = HttpResponse(
            content_type=(
                "application/vnd.openxmlformats-"
                "officedocument.spreadsheetml.sheet"
            )
        )

        filename = (
            f"reporte_consumos_atipicos_{period}.xlsx"
        )

        response[
            "Content-Disposition"
        ] = f'attachment; filename="{filename}"'

        wb.save(response)

        return response

class DebtByConceptReportAPIView(TenantSafeMixin, APIView):

    @staticmethod
    def _apply_date_range(queryset, field, start_date, end_date):
        """Filtra por fechas según el tipo de campo Django."""

        # Resolver el campo, incluyendo relaciones como debt__period.
        model = queryset.model
        field_object = None

        for part in field.split("__"):
            field_object = model._meta.get_field(part)

            if field_object.is_relation and field_object.related_model:
                model = field_object.related_model

        # DateTimeField necesita __date; DateField no.
        lookup_field = (
            f"{field}__date"
            if field_object.get_internal_type() == "DateTimeField"
            else field
        )

        if start_date:
            queryset = queryset.filter(
                **{f"{lookup_field}__gte": start_date}
            )

        if end_date:
            queryset = queryset.filter(
                **{f"{lookup_field}__lte": end_date}
            )

        return queryset


    @staticmethod
    def _period_text(start_date, end_date):
        if start_date and end_date:
            return f"DEL {start_date:%d/%m/%Y} AL {end_date:%d/%m/%Y}"
        if end_date:
            return f"HASTA EL {end_date:%d/%m/%Y}"
        if start_date:
            return f"DESDE EL {start_date:%d/%m/%Y}"
        return "DEUDA GLOBAL"

    def get(self, request):
        start_raw = request.query_params.get("start_date")
        end_raw = request.query_params.get("end_date")

        start_date = parse_date(start_raw) if start_raw else None
        end_date = parse_date(end_raw) if end_raw else None

        if start_raw and start_date is None:
            return Response(
                {
                    "detail": (
                        "La fecha de inicio no es válida. "
                        "Usa el formato YYYY-MM-DD."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if end_raw and end_date is None:
            return Response(
                {
                    "detail": (
                        "La fecha de fin no es válida. "
                        "Usa el formato YYYY-MM-DD."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if start_date and end_date and start_date > end_date:
            return Response(
                {
                    "detail": (
                        "La fecha de inicio no puede ser posterior "
                        "a la fecha de fin."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 1. Deudas de consumo
        debt_details = DebtDetail.objects.filter(
            debt__paid=False,
            debt__is_refinanced=False,
        )
        debt_details = self._apply_date_range(
            debt_details, "debt__period", start_date, end_date
        )

        consumption_debts = (
            debt_details
            .values(
                "concept_id",
                "concept__code",
                "concept__name",
                "concept__system_key",
            )
            .annotate(total=Sum("amount"))
            .order_by("concept__name")
        )

        # 2. Otros cargos
        service_charges = ServiceCharge.objects.filter(
            status="pending",
            is_refinanced=False,
        )
        service_charges = self._apply_date_range(
            service_charges, "created_at", start_date, end_date
        )

        service_debts = (
            service_charges
            .values(
                "concept_id",
                "concept__code",
                "concept__name",
                "concept__system_key",
            )
            .annotate(total=Sum("amount"))
            .order_by("concept__name")
        )

        # 3. Fraccionamientos
        installments = RefinancingInstallment.objects.filter(paid=False)
        installments = self._apply_date_range(
            installments, "due_date", start_date, end_date
        )

        refinancing_total = (
            installments.aggregate(total=Sum("total_amount"))["total"]
            or Decimal("0.00")
        )

        # Armar resultados
        results = []

        for item in consumption_debts:
            results.append(
                {
                    "source": "debt",
                    "concept_id": item["concept_id"],
                    "code": item["concept__code"],
                    "concept": item["concept__name"],
                    "system_key": item["concept__system_key"],
                    "total": item["total"] or Decimal("0.00"),
                }
            )

        for item in service_debts:
            results.append(
                {
                    "source": "service",
                    "concept_id": item["concept_id"],
                    "code": item["concept__code"],
                    "concept": item["concept__name"],
                    "system_key": item["concept__system_key"],
                    "total": item["total"] or Decimal("0.00"),
                }
            )

        if refinancing_total > 0:
            results.append(
                {
                    "source": "refinancing",
                    "concept_id": None,
                    "code": None,
                    "concept": "Fraccionamiento",
                    "system_key": None,
                    "total": refinancing_total,
                }
            )

        total_general = sum(
            (item["total"] for item in results),
            Decimal("0.00"),
        )

        html_string = render_to_string(
            "reports/debt_by_concept.html",
            {
                "results": results,
                "total_general": total_general,
                "period_text": self._period_text(start_date, end_date),
            },
            request=request,
        )

        pdf = HTML(
            string=html_string,
            base_url=request.build_absolute_uri("/"),
        ).write_pdf()

        response = HttpResponse(pdf, content_type="application/pdf")
        response["Content-Disposition"] = (
            'inline; filename="reporte_deudas_por_concepto.pdf"'
        )
        return response