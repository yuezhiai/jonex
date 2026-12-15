/** W4.6 结果契约的块类型（后端 `result_contract` 的 `blocks`）。 */
export interface ResultTextBlock {
  type: 'text';
  text: string;
}

export interface ResultColumn {
  name: string;
  display_name?: string;
  unit?: string;
  precision?: number | string;
  dimension?: string;
  type?: string;
}

export interface ResultTableBlock {
  type: 'table';
  columns: ResultColumn[];
  rows: unknown[][];
  row_count?: number;
  truncated?: boolean;
}

export interface ResultChartSeries {
  name: string;
  field: string;
}

export interface ResultChartBlock {
  type: 'chart';
  chart_type: 'line' | 'bar';
  x: string;
  series: ResultChartSeries[];
  /** Y 轴单位；后端量纲门禁通过时提供。 */
  y_unit?: string;
}

export type ResultBlock = ResultTextBlock | ResultTableBlock | ResultChartBlock;
