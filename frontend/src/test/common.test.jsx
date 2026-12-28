import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { Button, Field, Input } from '../components/common';

describe('common UI components', () => {
  it('renders Field label, required indicator, and shows error instead of hint', async () => {
    const user = userEvent.setup();
    render(
      <Field label="Job title" htmlFor="job-title" required hint="Shown to candidates" error="Job title is required">
        <Input id="job-title" placeholder="Backend Engineer" />
      </Field>,
    );

    const input = screen.getByLabelText(/Job title/);
    expect(screen.getByText('Job title is required')).toBeInTheDocument();
    expect(screen.queryByText('Shown to candidates')).not.toBeInTheDocument();

    await user.type(input, 'Senior Python Engineer');
    expect(input).toHaveValue('Senior Python Engineer');
  });

  it('defaults Button type to button and respects disabled state', async () => {
    const user = userEvent.setup();
    const onClick = vi.fn();

    const { rerender } = render(<Button onClick={onClick}>Save</Button>);
    const btn = screen.getByRole('button', { name: 'Save' });
    expect(btn).toHaveAttribute('type', 'button');

    await user.click(btn);
    expect(onClick).toHaveBeenCalledTimes(1);

    rerender(<Button disabled onClick={onClick}>Save</Button>);
    await user.click(btn);
    expect(onClick).toHaveBeenCalledTimes(1);
  });
});
