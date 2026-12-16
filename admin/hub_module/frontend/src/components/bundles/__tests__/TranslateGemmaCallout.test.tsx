import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

import TranslateGemmaCallout from '../TranslateGemmaCallout';

describe('TranslateGemmaCallout', () => {
  it('renders strongly recommended opt-in callout in free mode when disabled', () => {
    render(
      <TranslateGemmaCallout
        appId="penguintechinc.waddles.translate"
        draft={{ translation_provider: 'free_compare', enable_translategemma: false }}
        canEdit={true}
        onEnable={vi.fn()}
      />,
    );
    const region = screen.getByTestId('translategemma-callout');
    expect(region).toHaveAttribute('role', 'region');
    expect(region).toHaveTextContent('Strongly Recommended · Opt-in');
    expect(region).toHaveTextContent('placeholder-masked text');
    expect(screen.getByTestId('translategemma-enable-btn')).toBeInTheDocument();
  });

  it('calls onEnable on click without auto-saving', () => {
    const onEnable = vi.fn();
    render(
      <TranslateGemmaCallout
        appId="penguintechinc.waddles.translate"
        draft={{ translation_provider: 'free_compare', enable_translategemma: false }}
        canEdit={true}
        onEnable={onEnable}
      />,
    );
    fireEvent.click(screen.getByTestId('translategemma-enable-btn'));
    expect(onEnable).toHaveBeenCalledTimes(1);
  });

  it('hides when enabled, when google_cloud is selected, or for other bundles', () => {
    const { container: c1 } = render(
      <TranslateGemmaCallout
        appId="penguintechinc.waddles.translate"
        draft={{ translation_provider: 'free_compare', enable_translategemma: true }}
        canEdit={true}
        onEnable={vi.fn()}
      />,
    );
    expect(c1).toBeEmptyDOMElement();

    const { container: c2 } = render(
      <TranslateGemmaCallout
        appId="penguintechinc.waddles.translate"
        draft={{ translation_provider: 'google_cloud', enable_translategemma: false }}
        canEdit={true}
        onEnable={vi.fn()}
      />,
    );
    expect(c2).toBeEmptyDOMElement();

    const { container: c3 } = render(
      <TranslateGemmaCallout
        appId="penguintechinc.waddles.ping"
        draft={{}}
        canEdit={true}
        onEnable={vi.fn()}
      />,
    );
    expect(c3).toBeEmptyDOMElement();
  });

  it('hides the enable button in read-only mode', () => {
    render(
      <TranslateGemmaCallout
        appId="penguintechinc.waddles.translate"
        draft={{ translation_provider: 'free_compare', enable_translategemma: false }}
        canEdit={false}
        onEnable={vi.fn()}
      />,
    );
    expect(screen.getByTestId('translategemma-callout')).toBeInTheDocument();
    expect(screen.queryByTestId('translategemma-enable-btn')).toBeNull();
  });
});
