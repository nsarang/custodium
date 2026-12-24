from decimal import Decimal

import pandas as pd

from custodium.portfolio import Holdings


def apply_fx_exemption(net_fx_gain: Decimal, threshold: Decimal = Decimal("200")) -> Decimal:
    """
    Apply CRA's $200 annual individual net foreign currency exemption (ITA s. 39(1.1)).

    Net foreign-currency gains or losses of $200 or less are deemed nil;
    only the amount exceeding $200 is reportable.
    """
    if abs(net_fx_gain) <= threshold:
        return Decimal("0")
    if net_fx_gain > 0:
        return net_fx_gain - threshold
    return net_fx_gain + threshold


def calculate_yearly_gains(capgains, fx_exemption: bool = True):
    """
    Calculate capital gains by year from a list of capital gains records.

    Parameters
    ----------
    capgains : list
        List of capital gains records returned by `process_transactions()`
    fx_exemption : bool, optional
        Whether to apply CRA's $200 individual annual foreign currency exemption
        (ITA s. 39(1.1)) when records include an "Is FX" flag, defaults to True

    Returns
    -------
    DataFrame
        Summary of capital gains by year
    """
    if not capgains:
        return pd.DataFrame()

    df_capgains = pd.DataFrame(capgains)
    df_capgains["Date"] = pd.to_datetime(df_capgains["Date"])

    years = range(df_capgains["Date"].dt.year.min(), df_capgains["Date"].dt.year.max() + 1)
    has_fx_flag = "Is FX" in df_capgains.columns

    yearly_gains = []
    for year in years:
        yearly = df_capgains.query(f"'{year}-01-01' <= Date <= '{year}-12-31'")
        if not yearly.empty:
            if not has_fx_flag:
                yearly_sum = yearly.drop(columns="Date").sum().to_dict()
                yearly_sum["Year"] = year
                yearly_gains.append(yearly_sum)
            else:
                sec = yearly[~yearly["Is FX"]]
                fx = yearly[yearly["Is FX"]]
                sec_gain = sum(sec["Capital Gain"], Decimal("0"))
                fx_gain = sum(fx["Capital Gain"], Decimal("0"))
                reportable_fx = apply_fx_exemption(fx_gain) if fx_exemption else fx_gain
                row = {
                    "Year": year,
                    "Gross Proceeds": sum(yearly["Gross Proceeds"], Decimal("0")),
                    "Cost Base": sum(yearly["Cost Base"], Decimal("0")),
                    "Outlays": sum(yearly["Outlays"], Decimal("0"))
                    if "Outlays" in yearly.columns
                    else Decimal("0"),
                    "Superficial Loss": sum(yearly["Superficial Loss"], Decimal("0"))
                    if "Superficial Loss" in yearly.columns
                    else Decimal("0"),
                    "Security Capital Gain": sec_gain,
                    "FX Capital Gain": fx_gain,
                    "Reportable FX Gain": reportable_fx,
                    "Capital Gain": sec_gain + reportable_fx,
                }
                yearly_gains.append(row)

    return pd.DataFrame(yearly_gains)


def plot_holdings_history(
    holdings: Holdings,
    show_plot: bool = False,
    quantity_title: str = "Quantity",
    acb_title: str = "ACB",
    date_title: str = "Date",
    height: int = 600,
    width: int = 900,
    title: str = "Portfolio Holdings History",
):
    """
    Generate an interactive plot showing the history of holdings quantities and ACB.

    Creates a dual-axis plot with quantity on the primary y-axis and ACB on the
    secondary y-axis, both plotted over time.

    Parameters
    ----------
    holdings : Holdings
        The Holdings object containing historical data to plot
    show_plot : bool, optional
        Whether to display the plot immediately, defaults to True
    quantity_title : str, optional
        Title for the primary y-axis, defaults to "Quantity"
    acb_title : str, optional
        Title for the secondary y-axis, defaults to "ACB (CAD)"
    date_title : str, optional
        Title for the x-axis, defaults to "Date"
    height : int, optional
        Plot height in pixels, defaults to 600
    width : int, optional
        Plot width in pixels, defaults to 900
    title : str, optional
        Title for the plot

    Returns
    -------
    plotly.graph_objects.Figure
        The generated figure object for further customization or saving

    Examples
    --------
    >>> fig = plot_holdings_history(holdings)
    >>> # Save to file instead of displaying
    >>> fig.write_html("holdings_history.html")
    >>> # Customize further
    >>> fig.update_layout(title="My Portfolio History")
    """
    import plotly.express as px
    from plotly.subplots import make_subplots

    if len(holdings.df) == 0:
        raise ValueError("Holdings contain no data to plot")

    # Create quantity plot
    fig_quantity = px.line(holdings.df, x="date", y="quantity", color="asset", markers=True)

    # Create ACB plot
    fig_acb = px.line(holdings.df, x="date", y="acb", color="asset")

    # Update ACB traces to use secondary y-axis and dashed lines
    fig_acb.update_traces(yaxis="y2", line=dict(dash="dashdot"))

    # Combine into a single figure with dual y-axes
    subfig = make_subplots(specs=[[{"secondary_y": True}]])
    subfig.add_traces(fig_quantity.data + fig_acb.data)

    subfig.layout.xaxis.title = date_title
    subfig.layout.yaxis.title = f"{quantity_title} (solid lines)"
    subfig.layout.yaxis2.title = f"{acb_title} (dashed lines)"

    subfig.update_layout(
        title=dict(text=title, x=0.5, xanchor="center", font=dict(weight="bold", size=18)),
        legend=dict(x=1.05, xanchor="left", y=0.5, yanchor="middle"),
    )

    subfig.update_layout(height=height, width=width)

    if show_plot:
        subfig.show()

    return subfig
