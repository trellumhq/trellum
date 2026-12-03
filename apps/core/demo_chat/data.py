"""Fixed fabricated order-level data and trusted native report composition."""
from datetime import date, timedelta
import pandas as pd


def sales():
    rows = []
    for day in range(90):
        for r, region in enumerate(('North', 'South', 'East', 'West')):
            for c, channel in enumerate(('Direct', 'Partner')):
                for order in range(3 + (day + r + c) % 5):
                    units = 1 + (day + order + r) % 7
                    revenue = units * (45 + 15 * c + 5 * r)
                    rows.append(dict(day=date(2026, 8, 1) + timedelta(days=day), region=region,
                        channel=channel, orders=1, units=units, revenue=revenue,
                        cost=round(revenue * (0.58 + 0.04 * c)),
                        late=int((day + order + r + c) % 9 == 0)))
    return pd.DataFrame(rows)


def tables(frame=None):
    frame = sales() if frame is None else frame
    a = frame.groupby('region', sort=True)[['orders', 'revenue', 'late']].sum().reset_index()
    b = frame.groupby('channel', sort=True)[['orders', 'revenue', 'cost']].sum().reset_index()
    return [dict(label='Regional sales · synthetic · EUR', columns=['Region', 'Orders', 'Revenue EUR', 'Late orders'], rows=a.values.tolist()),
            dict(label='Channel economics · synthetic · EUR', columns=['Channel', 'Orders', 'Revenue EUR', 'Cost EUR'], rows=b.values.tolist())]


def context(title, *, operations=False, north=False):
    from trellum.report import ReportContext
    frame = sales()
    if north:
        frame = frame[frame.region == 'North'].copy()
    ctx = ReportContext({'name': title}, 'chat-review', '/unused')
    compose(ctx, frame, operations=operations)
    return ctx


def compose(ctx, frame, *, operations=False):
    """Same trusted composition supplied as reviewable layout.py source."""
    from trellum.components import DataSource, FilterBar, KpiRow, LineChart, DataTable, Grid, Panel
    ctx.set_header(subtitle='SIMULATION · fabricated orders · 1 Aug–29 Oct 2026 · EUR · fixed trusted fixture; no generated code executed')
    ctx.add_section('', [DataSource('sales', frame), FilterBar('sales', frame, [
        {'column': 'region', 'label': 'Region'}, {'column': 'channel', 'label': 'Channel'},
        {'column': 'day', 'type': 'date_range', 'label': 'Order date'}])])
    metric = 'late' if operations else 'revenue'
    label = 'Late orders' if operations else 'Revenue EUR'
    ctx.add_section('Fulfilment' if operations else 'Sales overview', [
        KpiRow([{'label': label, 'column': metric, 'agg': 'sum', 'format': 'number'},
                {'label': 'Orders', 'column': 'orders', 'agg': 'sum', 'format': 'number'}], dataset_id='sales'),
        Grid([Panel([LineChart(frame, 'day', metric, title=label + ' by day', dataset_id='sales')]),
              Panel([DataTable(frame, 'Fabricated orders', columns=['day','region','channel','units','revenue','late'],
                               dataset_id='sales', sortable=True, searchable=True)])], columns=2)])
